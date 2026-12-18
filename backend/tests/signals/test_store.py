"""The decision store. A restart must find what was there, so most tests read through a second ``SignalStore`` on
the same file. Everything is written under ``tmp_path``."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.signals.store import Outgoing, Signal, SignalStore

IST = ZoneInfo("Asia/Kolkata")
TODAY = date(2026, 11, 27)


def ist(day: int, hour: int, minute: int, second: int = 0) -> datetime:
    """A moment of November 2026 given in India time, as UTC."""
    return datetime(2026, 11, day, hour, minute, second, tzinfo=IST).astimezone(timezone.utc)


NOW = ist(27, 10, 35)


def signal(signal_id: str = "20261127-1035-01", **changed) -> Signal:
    values = dict(
        signal_id=signal_id, kind="published", state="pending", dry_run=True, settings_version="abc123",
        created_at=NOW, direction="UP", symbol="NIFTY26D0125800CE", expiry=date(2026, 12, 1), strike=25800.0,
        side="BUY", limit=140.55, stop=91.35, target=238.95, invalidation=25610.0,
        valid_until=NOW + timedelta(seconds=180), time_stop=ist(27, 15, 10), lot_size=65, quantity=65,
        premium_total=9135.75, loss_at_stop=3198.0, delta=0.41, iv=0.12, spread_pct=0.07,
        reasons=("breakout", "delta", "spread"),
    )
    values.update(changed)
    return Signal(**values)


def at(path: Path) -> SignalStore:
    return SignalStore(path / "signals.db")


def decide(store: SignalStore, when: datetime = NOW, *signals: Signal, status="no_trade", reason="no_breakout"):
    store.add_decision(when, status, reason, signals[0].signal_id if signals else None, "abc123",
                       when.isoformat(), signals=signals)


def test_a_signal_starts_unfilled_and_unproven():
    made = signal()

    assert (made.fill_price, made.exit_price, made.exit_reason) == (None, None, None)
    assert made.evidence == "UNPROVEN"


def test_a_signal_reads_back_as_written_with_utc_times(tmp_path):
    at(tmp_path).add_signal(signal(created_at=NOW.astimezone(IST), dry_run=False))

    read = at(tmp_path).signal("20261127-1035-01")

    assert read == signal(dry_run=False)
    for moment in (read.created_at, read.valid_until, read.time_stop):
        assert moment.utcoffset() == timedelta(0)
    assert read.reasons == ("breakout", "delta", "spread") and read.dry_run is False


def test_an_unknown_signal_is_none(tmp_path):
    assert at(tmp_path).signal("20261127-1035-09") is None


def test_a_time_without_a_zone_is_refused(tmp_path):
    store = at(tmp_path)

    with pytest.raises(Exception):
        store.add_signal(signal(valid_until=datetime(2026, 11, 27, 10, 38)))
    with pytest.raises(ValueError):
        store.add_decision(datetime(2026, 11, 27, 10, 35), "no_trade", "x", None, "abc123", None)
    assert store.signal("20261127-1035-01") is None


def test_the_same_id_cannot_be_used_twice(tmp_path):
    at(tmp_path).add_signal(signal())

    with pytest.raises(Exception):
        at(tmp_path).add_signal(signal(limit=1.0))
    assert at(tmp_path).signal("20261127-1035-01").limit == 140.55


def test_a_decision_and_its_signals_are_written_together(tmp_path):
    store = at(tmp_path)
    pair = (signal(), signal("20261127-1035-02", kind="baseline"))

    decide(store, NOW, *pair, status="published", reason="breakout")

    (record,) = at(tmp_path).decisions(TODAY)
    assert (record.at, record.status, record.reason) == (NOW, "published", "breakout")
    assert record.signal_id == "20261127-1035-01" and record.settings_version == "abc123"
    assert record.snapshot_key == NOW.isoformat() and record.at.utcoffset() == timedelta(0)
    assert [at(tmp_path).signal(s.signal_id) for s in pair] == list(pair)


def test_a_cycle_that_cannot_be_written_whole_leaves_nothing(tmp_path):
    store = at(tmp_path)
    store.add_signal(signal("20261127-1035-02"))

    with pytest.raises(Exception):
        decide(store, NOW, signal(), signal("20261127-1035-02", kind="baseline"), status="published")

    assert at(tmp_path).decisions(TODAY) == [] and at(tmp_path).signal("20261127-1035-01") is None


def test_decisions_are_those_of_one_india_day_in_order(tmp_path):
    store = at(tmp_path)
    just_after_midnight = ist(27, 0, 30)  # still 26 November in UTC
    for when, reason in ((ist(26, 23, 59), "before"), (just_after_midnight, "first"), (NOW, "second"),
                         (ist(28, 0, 0), "after")):
        decide(store, when, reason=reason)

    assert [record.reason for record in store.decisions(TODAY)] == ["first", "second"]


def test_open_signals_are_those_pending_or_filled_of_every_kind_and_day(tmp_path):
    store = at(tmp_path)
    for number, (kind, state) in enumerate([
        ("published", "pending"), ("blocked", "filled"), ("baseline", "pending"), ("published", "exited"),
        ("published", "expired"), ("published", "unscored"),
    ], start=1):
        store.add_signal(signal(f"20261127-1035-{number:02d}", kind=kind, state=state))
    store.add_signal(signal("20261126-1035-01", created_at=ist(26, 10, 35)))

    assert [s.signal_id for s in at(tmp_path).open_signals()] == [
        "20261126-1035-01", "20261127-1035-01", "20261127-1035-02", "20261127-1035-03"]


def test_update_signal_changes_what_happened_to_it(tmp_path):
    store = at(tmp_path)
    store.add_signal(signal())

    store.update_signal("20261127-1035-01", state="filled", fill_price=140.2)
    store.update_signal("20261127-1035-01", state="exited", exit_price=91.0, exit_reason="stop")

    read = at(tmp_path).signal("20261127-1035-01")
    assert read == signal(state="exited", fill_price=140.2, exit_price=91.0, exit_reason="stop")


@pytest.mark.parametrize("fields", [
    {"limit": 1.0}, {"stop": 1.0}, {"kind": "baseline"}, {"dry_run": False}, {"signal_id": "x"}, {"nonsense": 1},
    {"state": "open"},
])
def test_what_was_published_cannot_be_changed(tmp_path, fields):
    store = at(tmp_path)
    store.add_signal(signal())

    with pytest.raises(ValueError):
        store.update_signal("20261127-1035-01", **fields)
    assert store.signal("20261127-1035-01") == signal()


def test_updating_an_unknown_signal_is_refused(tmp_path):
    with pytest.raises(KeyError):
        at(tmp_path).update_signal("20261127-1035-01", state="filled")


def test_proposed_sides_are_those_published_or_blocked_that_day(tmp_path):
    store = at(tmp_path)
    store.add_signal(signal("20261126-1035-01", created_at=ist(26, 10, 35), direction="DOWN"))
    store.add_signal(signal("20261127-1035-02", kind="baseline", direction="DOWN"))
    assert store.proposed_sides(TODAY) == set()

    store.add_signal(signal(state="expired"))
    assert store.proposed_sides(TODAY) == {"UP"}

    store.add_signal(signal("20261127-1040-03", kind="blocked", direction="DOWN"))
    assert at(tmp_path).proposed_sides(TODAY) == {"UP", "DOWN"}


def test_published_today_counts_published_signals_of_the_india_day(tmp_path):
    store = at(tmp_path)
    store.add_signal(signal("20261126-1035-01", created_at=ist(26, 10, 35)))
    store.add_signal(signal("20261127-1035-01", state="exited"))
    store.add_signal(signal("20261127-1035-02", kind="baseline"))
    store.add_signal(signal("20261127-1035-03", kind="blocked"))
    store.add_signal(signal("20261127-0030-04", created_at=ist(27, 0, 30)))

    assert store.published_today(TODAY) == 2
    assert [s.signal_id for s in store.signals_on(TODAY, "published")] == ["20261127-0030-04", "20261127-1035-01"]
    assert len(store.signals_on(TODAY)) == 4


def test_new_ids_carry_the_india_time_and_run_through_the_day(tmp_path):
    store = at(tmp_path)

    assert store.new_signal_ids(NOW, 2) == ["20261127-1035-01", "20261127-1035-02"]

    store.add_signal(signal("20261127-1035-01"))
    store.add_signal(signal("20261127-1035-02", kind="baseline"))
    # After a restart, also in the same minute.
    assert at(tmp_path).new_signal_ids(NOW, 1) == ["20261127-1035-03"]
    assert at(tmp_path).new_signal_ids(ist(27, 11, 2, 59), 2) == ["20261127-1102-03", "20261127-1102-04"]
    assert at(tmp_path).new_signal_ids(ist(28, 0, 30), 1) == ["20261128-0030-01"]  # 27 November in UTC


def test_new_ids_go_on_past_ninety_nine(tmp_path):
    store = at(tmp_path)
    store.add_signal(signal("20261127-1035-99"))
    store.add_signal(signal("20261127-1035-100"))

    assert store.new_signal_ids(NOW, 1) == ["20261127-1035-101"]


def test_reports_are_kept_in_order(tmp_path):
    store = at(tmp_path)
    store.add_report("20261127-1035-01", "took", 140.2, NOW.astimezone(IST))
    store.add_report("20261127-1040-02", "skipped", None, NOW)
    store.add_report("20261127-1035-01", "closed", 150.0, NOW + timedelta(minutes=5))

    read = at(tmp_path).reports("20261127-1035-01")

    assert [(r.signal_id, r.action, r.price, r.at) for r in read] == [
        ("20261127-1035-01", "took", 140.2, NOW),
        ("20261127-1035-01", "closed", 150.0, NOW + timedelta(minutes=5)),
    ]
    assert read[0].at.utcoffset() == timedelta(0)
    assert at(tmp_path).reports("20261127-1040-02")[0].price is None


def test_the_owner_holds_a_position_from_took_until_closed(tmp_path):
    store = at(tmp_path)
    store.add_signal(signal("20261126-1035-01", created_at=ist(26, 10, 35), state="exited"))
    assert not store.owner_position_open()

    store.add_report("20261126-1035-01", "took", 140.2, NOW)
    assert at(tmp_path).owner_position_open()  # whatever the day and the system's own record say

    store.add_report("20261126-1035-01", "closed", 150.0, NOW)
    assert not at(tmp_path).owner_position_open()


def test_a_skipped_signal_is_no_position(tmp_path):
    store = at(tmp_path)
    store.add_report("20261127-1035-01", "skipped", None, NOW)

    assert not store.owner_position_open()


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_counts_can_be_asked_for_one_mode(tmp_path, dry_run):
    store = at(tmp_path)
    store.add_signal(signal(dry_run=dry_run))
    store.add_report("20261127-1035-01", "took", 140.2, NOW)
    day = date(2026, 11, 27)

    for mode, found in ((dry_run, 1), (not dry_run, 0), (None, 1)):
        assert len(store.open_signals(mode)) == found
        assert len(store.signals_on(day, "published", mode)) == found
        assert store.published_today(day, mode) == found
        assert len(store.proposed_sides(day, mode)) == found
        assert len(store.open_positions(mode)) == found
        assert store.owner_position_open(mode) is bool(found)


@pytest.mark.parametrize("dry_run", [True, False, None])
def test_a_position_on_a_signal_that_is_not_stored_blocks_every_mode(tmp_path, dry_run):
    store = at(tmp_path)
    store.add_report("20261126-1035-01", "took", 140.2, NOW)

    assert store.owner_position_open(dry_run)


def test_waiting_alerts_can_be_asked_for_one_mode_and_old_ones_are_a_dry_runs(tmp_path):
    import sqlite3

    store = at(tmp_path)
    store.queue_alerts([outgoing("stop", dry_run=False), outgoing("target", dry_run=True), outgoing("expired")])
    with sqlite3.connect(tmp_path / "signals.db") as old:  # queued before the mode was kept
        old.execute("UPDATE alert SET dry_run = NULL WHERE kind = 'expired'")

    assert [a.kind for a in store.undelivered_alerts(False)] == ["stop"]
    assert [a.kind for a in store.undelivered_alerts(True)] == ["target", "expired"]
    assert len(store.undelivered_alerts()) == 3


def test_an_alert_is_sent_only_once_it_was_delivered(tmp_path):
    store = at(tmp_path)
    key = ("20261127-1035-01", "system", "target")
    assert not store.alert_sent(*key)

    store.add_alert(*key, NOW, False)
    assert not store.alert_sent(*key)

    store.add_alert(*key, NOW, True)
    assert at(tmp_path).alert_sent(*key)
    assert not store.alert_sent("20261127-1035-01", "owner", "target")
    assert not store.alert_sent("20261127-1035-01", "system", "stop")
    assert not store.alert_sent("20261127-1035-02", "system", "target")


def test_the_folder_of_the_database_is_made(tmp_path):
    SignalStore(tmp_path / "not" / "there" / "signals.db").add_signal(signal())

    assert (tmp_path / "not" / "there" / "signals.db").is_file()


# --- the link between a baseline and its rule signal --------------------------------------------------------------


def test_a_baseline_keeps_the_id_of_its_rule_signal(tmp_path):
    store = at(tmp_path)
    decide(store, NOW, signal(), signal("20261127-1035-02", kind="baseline", paired_with="20261127-1035-01"),
           status="published")

    assert at(tmp_path).signal("20261127-1035-02").paired_with == "20261127-1035-01"
    assert at(tmp_path).signal("20261127-1035-01").paired_with is None


def test_an_older_file_without_the_new_columns_is_brought_up_to_date(tmp_path):
    import sqlite3

    path = tmp_path / "signals.db"
    SignalStore(path).add_signal(signal())
    with sqlite3.connect(path) as old:  # as a file made before the columns existed
        old.execute("ALTER TABLE signal DROP COLUMN paired_with")
        old.execute("ALTER TABLE alert DROP COLUMN text")

    store = SignalStore(path)
    store.add_signal(signal("20261127-1035-02", kind="baseline", paired_with="20261127-1035-01"))

    assert store.signal("20261127-1035-01") == signal()
    assert store.signal("20261127-1035-02").paired_with == "20261127-1035-01"
    store.queue_alerts([Outgoing("20261127-1035-01", "system", "stop", "text", NOW, dry_run=False)])
    assert [a.text for a in store.undelivered_alerts()] == ["text"]


def test_the_database_lets_another_process_write_while_it_is_open(tmp_path):
    import sqlite3

    store = at(tmp_path)
    store.add_signal(signal())
    with sqlite3.connect(tmp_path / "signals.db") as other:
        assert other.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


# --- alerts waiting to go out -------------------------------------------------------------------------------------


def outgoing(kind: str = "stop", signal_id: str = "20261127-1035-01", track: str = "system", **changed) -> Outgoing:
    values = dict(signal_id=signal_id, track=track, kind=kind, text=f"{kind} text", at=NOW, dry_run=True)
    values.update(changed)
    return Outgoing(**values)


def test_an_alert_is_queued_once_per_signal_track_and_kind(tmp_path):
    store = at(tmp_path)

    first = store.queue_alerts([outgoing("stop"), outgoing("stop", track="owner")])
    again = at(tmp_path).queue_alerts([outgoing("stop", text="other text"), outgoing("target")])

    assert len(first) == 2 and len(again) == 1
    waiting = at(tmp_path).undelivered_alerts()
    assert [(a.track, a.kind, a.text) for a in waiting] == [
        ("system", "stop", "stop text"), ("owner", "stop", "stop text"), ("system", "target", "target text")]
    assert at(tmp_path).alert_kinds("20261127-1035-01", "system") == {"stop", "target"}


def test_an_alert_not_kept_to_once_may_be_queued_again(tmp_path):
    store = at(tmp_path)
    store.queue_alerts([outgoing("watching", signal_id="", track="all", once=False)])
    store.queue_alerts([outgoing("watching", signal_id="", track="all", once=False)])

    assert len(store.undelivered_alerts()) == 2


def test_a_change_and_its_alert_are_written_together(tmp_path, monkeypatch):
    store = at(tmp_path)
    store.add_signal(signal(state="filled", fill_price=140.55))

    store.update_signal("20261127-1035-01", alerts=[outgoing("stop")], state="exited", exit_price=91.0,
                        exit_reason="stop")

    assert at(tmp_path).signal("20261127-1035-01").state == "exited"
    assert [a.kind for a in at(tmp_path).undelivered_alerts()] == ["stop"]

    with pytest.raises(ValueError):
        store.update_signal("20261127-1035-01", alerts=[outgoing("target")], limit=1.0)
    assert [a.kind for a in at(tmp_path).undelivered_alerts()] == ["stop"]


def test_each_delivery_is_recorded_and_a_delivered_alert_no_longer_waits(tmp_path):
    store = at(tmp_path)
    (alert_id,) = store.queue_alerts([outgoing("stop")])

    store.mark_delivery(alert_id, False, NOW + timedelta(seconds=3))
    (waiting,) = at(tmp_path).undelivered_alerts()
    assert (waiting.attempts, waiting.delivered) == (1, False)
    assert not store.alert_sent("20261127-1035-01", "system", "stop")

    store.mark_delivery(alert_id, True, NOW + timedelta(seconds=9))
    assert at(tmp_path).undelivered_alerts() == []
    assert at(tmp_path).alert_sent("20261127-1035-01", "system", "stop")


def test_a_dropped_alert_no_longer_waits_and_was_not_sent(tmp_path):
    store = at(tmp_path)
    (alert_id,) = store.queue_alerts([outgoing("signal", stale_after=NOW)])
    (waiting,) = store.undelivered_alerts()
    assert waiting.stale_after == NOW

    store.drop_alert(alert_id, NOW + timedelta(seconds=1))

    assert at(tmp_path).undelivered_alerts() == []
    assert not store.alert_sent("20261127-1035-01", "system", "signal")


def test_every_signal_comes_back_oldest_first_across_days_and_kinds(tmp_path):
    store = at(tmp_path)
    later = signal("20261128-1035-01", created_at=NOW + timedelta(days=1))
    for made in (later, signal("20261127-1035-02", kind="baseline", paired_with="20261127-1035-01"), signal()):
        store.add_signal(made)

    assert [s.signal_id for s in store.every_signal()] == ["20261127-1035-01", "20261127-1035-02", "20261128-1035-01"]
