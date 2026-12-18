"""The day's report as text, read from a ``SignalStore`` under ``tmp_path``."""

from datetime import date

import pytest

from app.signals.costs import round_trip
from app.signals.report import report_lines, save_report
from tests.signals.test_costs import RATES
from tests.signals.test_store import NOW, TODAY, at, decide, ist, signal

VERSION = "abc123"
ENDING = "Quotes are sampled, so moves between samples are missed. Not financial advice."
CHARGES = round_trip(RATES, 100.0, 130.0, 65)
WIN = 1950 - CHARGES  # bought 100, sold 130, 65 units
LOSS = -650 - round_trip(RATES, 100.0, 90.0, 65)  # the baseline: bought 100, sold 90


def won(signal_id="20261127-1035-01", **changed):
    values = dict(state="exited", fill_price=100.0, exit_price=130.0, exit_reason="target")
    values.update(changed)
    return signal(signal_id, **values)


def twin(rule, **changed):
    values = dict(kind="baseline", paired_with=rule.signal_id, direction="DOWN", state="exited",
                  fill_price=100.0, exit_price=90.0, exit_reason="stop")
    values.update(changed)
    return signal(rule.signal_id + "-b", **values)


def stored(tmp_path, *signals, status="published"):
    store = at(tmp_path)
    decide(store, NOW, *signals, status=status, reason="breakout")
    return store


def text(store, costs=RATES, day=TODAY):
    return "\n".join(report_lines(store, day, costs, VERSION))


def test_an_empty_day_is_a_short_report_not_an_error(tmp_path):
    lines = report_lines(at(tmp_path), TODAY, RATES, VERSION)

    assert lines[0] == "Signal report 2026-11-27 (NET after charges)"
    assert "Decisions: 0" in lines
    assert lines[-1] == ENDING
    assert any(line.startswith("Evidence (settings abc123): 0 of 200 closed pairs") for line in lines)


def test_a_day_with_a_winning_signal_shows_each_number(tmp_path):
    rule = won()
    store = stored(tmp_path, rule, twin(rule))

    report = text(store)

    assert "Decisions: 1 (published 1, blocked 0, no_trade 0), first 10:35, last 10:35" in report
    assert "Published signals: 1" in report
    assert f"20261127-1035-01 (dry run)  BUY NIFTY26D0125800CE  bought 100.00, sold 130.00 (target)  {WIN:+.2f}" in report
    assert f"{WIN:+.2f}  | baseline {LOSS:+.2f}" in report
    assert f"Day: rule {WIN:+.2f}, baseline {LOSS:+.2f}" in report
    assert "Unscored: 0 of 1" in report and "WARNING" not in report
    assert f"Evidence (settings abc123): 1 of 200 closed pairs, mean difference {WIN - LOSS:+.2f}: UNPROVEN" in report
    assert "95% interval" not in report


def test_the_first_and_last_decision_are_shown_in_india_time(tmp_path):
    store = at(tmp_path)
    decide(store, ist(27, 9, 15), reason="no_breakout; range 12")
    decide(store, ist(27, 15, 29), reason="no_breakout; range 14")

    report = text(store)

    assert "Decisions: 2 (published 0, blocked 0, no_trade 2), first 09:15, last 15:29" in report
    assert "  no_trade  no_breakout  x2" in report


def test_the_commonest_reason_comes_first(tmp_path):
    store = at(tmp_path)
    decide(store, ist(27, 9, 15), reason="stale_quote")
    decide(store, ist(27, 9, 16), reason="no_breakout")
    decide(store, ist(27, 9, 17), reason="no_breakout")

    lines = report_lines(store, TODAY, RATES, VERSION)

    assert lines.index("  no_trade  no_breakout  x2") < lines.index("  no_trade  stale_quote  x1")


def test_a_signal_still_open_is_listed_and_left_out_of_the_day(tmp_path):
    rule = won(state="filled", exit_price=None, exit_reason=None)
    store = stored(tmp_path, rule, twin(rule))

    report = text(store)

    assert "still open" in report
    assert "Day: rule +0.00, baseline +0.00" in report
    assert "0 of 200 closed pairs" in report


def test_a_signal_never_filled_says_so_and_scores_nothing(tmp_path):
    rule = won(state="expired", fill_price=None, exit_price=None, exit_reason=None)
    store = stored(tmp_path, rule, twin(rule, state="expired", fill_price=None, exit_price=None, exit_reason=None))

    report = text(store)

    assert "not filled" in report
    assert "Day: rule +0.00, baseline +0.00" in report


def test_an_unscored_signal_warns_above_ten_percent(tmp_path):
    rule = won(state="unscored", exit_price=None, exit_reason="data_gap")
    store = stored(tmp_path, rule, twin(rule))

    report = text(store)

    assert "unscored (data gap)" in report
    assert "Unscored: 1 of 1 - WARNING above 10%" in report


def test_the_owners_trade_is_scored_from_what_they_reported(tmp_path):
    rule = won()
    store = stored(tmp_path, rule, twin(rule))
    store.add_report(rule.signal_id, "took", 101.0, ist(27, 10, 40))
    store.add_report(rule.signal_id, "closed", 120.0, ist(27, 11, 0))

    report = text(store)

    mine = (120 - 101) * 65 - round_trip(RATES, 101.0, 120.0, 65)
    assert f"  20261127-1035-01  took 101.00, closed 120.00  {mine:+.2f}" in report


def test_a_took_report_with_no_close_is_listed_as_open(tmp_path):
    rule = won()
    store = stored(tmp_path, rule, twin(rule))
    store.add_report(rule.signal_id, "took", 101.0, ist(27, 10, 40))

    assert "  20261127-1035-01  took 101.00, not closed yet" in text(store)


def test_no_reports_say_none(tmp_path):
    rule = won()

    assert "Your reported trades: none" in text(stored(tmp_path, rule, twin(rule)))


def test_a_blocked_signal_is_apart_and_does_not_count_as_a_trade(tmp_path):
    blocked = won("20261127-1035-02", kind="blocked")
    store = stored(tmp_path, blocked, status="blocked")

    report = text(store)

    assert "Published signals: 0" in report
    assert "Blocked signals (not traded, what would have happened): 1" in report
    assert "  20261127-1035-02  BUY NIFTY26D0125800CE" in report
    assert "Day: rule +0.00, baseline +0.00" in report


def test_without_charges_the_title_says_gross_and_nothing_is_proven(tmp_path):
    rule = won()
    store = stored(tmp_path, rule, twin(rule))

    report = report_lines(store, TODAY, None, VERSION)

    assert report[0] == "Signal report 2026-11-27 (GROSS, charges not set)"
    assert "Day: rule +1950.00, baseline -650.00" in report


def test_a_hand_trading_signal_is_labelled(tmp_path):
    rule = won(dry_run=False)

    assert "(hand trading)" in text(stored(tmp_path, rule, twin(rule, dry_run=False)))


def test_another_day_is_not_mixed_in(tmp_path):
    rule = won()
    store = stored(tmp_path, rule, twin(rule))

    assert "Decisions: 0" in text(store, day=date(2026, 11, 28))


def test_the_report_is_saved_and_a_second_one_replaces_it(tmp_path):
    first = save_report(tmp_path / "reports", TODAY, ["one", "two"])
    second = save_report(tmp_path / "reports", TODAY, ["three"])

    assert first == second == tmp_path / "reports" / "2026-11-27.txt"
    assert second.read_text(encoding="utf-8").splitlines() == ["three"]
    assert [p.name for p in (tmp_path / "reports").iterdir()] == ["2026-11-27.txt"]


def test_the_evidence_counts_pairs_of_every_day_not_only_the_reported_one(tmp_path):
    rule = won()
    store = stored(tmp_path, rule, twin(rule))

    report = text(store, day=date(2026, 11, 28))

    assert "Published signals: 0" in report
    assert "Evidence (settings abc123): 1 of 200 closed pairs" in report


@pytest.mark.parametrize("state", ["unscored", "pending", "filled", "missing"])
def test_the_day_line_says_when_a_scored_signal_has_no_baseline_score(tmp_path, state):
    rule = won()
    others = [] if state == "missing" else [twin(rule, state=state, exit_price=None, exit_reason=None)]
    store = stored(tmp_path, rule, *others)

    report = text(store)

    assert f"Day: rule {WIN:+.2f}, baseline +0.00 - not like for like: 1 with no baseline score" in report


@pytest.mark.parametrize("state", ["unscored", "filled"])
def test_the_day_line_says_what_it_leaves_out(tmp_path, state):
    rule = won(state=state, exit_price=None, exit_reason=None)
    store = stored(tmp_path, rule, twin(rule))

    assert "Day: rule +0.00, baseline +0.00 - left out: 1 open or unscored" in text(store)


def test_a_day_run_dry_and_by_hand_is_not_added_together(tmp_path):
    dry, hand = won("20261127-1035-01"), won("20261127-1135-02", dry_run=False)
    store = stored(tmp_path, dry, twin(dry), hand, twin(hand, dry_run=False))

    report = text(store)

    assert f"Day (dry run): rule {WIN:+.2f}, baseline {LOSS:+.2f}" in report
    assert f"Day (hand trading): rule {WIN:+.2f}, baseline {LOSS:+.2f}" in report
    assert "Day: rule" not in report


def test_the_evidence_says_how_many_pairs_a_data_gap_left_out(tmp_path):
    kept = won("20261127-1035-01")
    lost = won("20261127-1135-02", direction="DOWN", state="unscored", exit_price=None, exit_reason="data_gap")
    store = stored(tmp_path, kept, twin(kept), lost, twin(lost))

    report = text(store, day=date(2026, 11, 28))

    assert "  Left out for missing data: 1 of 2 (unscored, or no scored baseline) - WARNING above 10%" in report


def test_the_evidence_says_nothing_about_gaps_when_there_are_none(tmp_path):
    rule = won()

    assert "Left out" not in text(stored(tmp_path, rule, twin(rule)))
