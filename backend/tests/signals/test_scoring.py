"""Scoring a signal in rupees, pairing it with its baseline, and deciding what the pairs prove. Pure: no files."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.signals.costs import Costs
from app.signals.scoring import NEEDED, Pair, evidence, interval, left_out, net_rupees, outcome, pairs
from tests.signals.test_costs import RATES
from tests.signals.test_store import signal

VERSION = "abc123"
CHARGES = 66.3554883


def made(signal_id: str, day: int = 27, hour: int = 10, **changed):
    """A published signal bought at 100 and sold at 130, 65 units, created at ``hour`` IST of November ``day``."""
    when = datetime(2026, 11, day, hour, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))).astimezone(timezone.utc)
    values = dict(created_at=when, state="exited", fill_price=100.0, exit_price=130.0, exit_reason="target")
    values.update(changed)
    return signal(signal_id, **values)


def baseline_of(rule, **changed):
    values = dict(kind="baseline", paired_with=rule.signal_id, direction="DOWN", state="exited",
                  fill_price=100.0, exit_price=90.0, exit_reason="stop", created_at=rule.created_at)
    values.update(changed)
    return signal(rule.signal_id + "b", **values)


def test_net_rupees_without_costs_is_the_move_times_the_units():
    assert net_rupees(100.0, 130.0, 65, None) == 1950.0


def test_net_rupees_takes_the_charges_off():
    assert net_rupees(100.0, 130.0, 65, RATES) == pytest.approx(1950 - CHARGES)


def test_an_exited_signal_scores_its_net():
    assert outcome(made("a"), RATES) == pytest.approx(1950 - CHARGES)


def test_an_expired_signal_scores_nothing():
    assert outcome(made("a", state="expired", fill_price=None, exit_price=None), RATES) == 0.0


@pytest.mark.parametrize("state", ["pending", "filled", "unscored"])
def test_a_signal_not_closed_has_no_score(state):
    assert outcome(made("a", state=state, exit_price=None), RATES) is None


def test_a_published_signal_and_its_baseline_make_a_pair():
    rule = made("20261127-1000-01")

    found = pairs([rule, baseline_of(rule)], None, VERSION)

    assert found == [Pair(rule.signal_id, date(2026, 11, 27), 1950.0, -650.0)]


@pytest.mark.parametrize("kind", ["blocked", "baseline"])
def test_only_published_signals_make_a_pair(kind):
    rule = made("20261127-1000-01", kind=kind)

    assert pairs([rule, baseline_of(rule)], None, VERSION) == []


@pytest.mark.parametrize("state", ["expired", "unscored", "pending", "filled"])
def test_a_rule_signal_not_closed_makes_no_pair(state):
    rule = made("20261127-1000-01", state=state)

    assert pairs([rule, baseline_of(rule)], None, VERSION) == []


def test_a_baseline_that_never_filled_scores_zero():
    rule = made("20261127-1000-01")

    found = pairs([rule, baseline_of(rule, state="expired", fill_price=None, exit_price=None)], None, VERSION)

    assert [p.baseline for p in found] == [0.0]


@pytest.mark.parametrize("state", ["unscored", "pending", "filled"])
def test_a_baseline_not_closed_drops_the_pair(state):
    rule = made("20261127-1000-01")

    assert pairs([rule, baseline_of(rule, state=state)], None, VERSION) == []


def test_a_missing_baseline_drops_the_pair():
    assert pairs([made("20261127-1000-01")], None, VERSION) == []


def test_one_pair_per_day_and_direction_the_earlier():
    dry = made("20261127-1000-01", hour=10, dry_run=True)
    hand = made("20261127-1100-02", hour=11, dry_run=False, exit_price=150.0)

    found = pairs([hand, dry, baseline_of(dry), baseline_of(hand)], None, VERSION)

    assert [p.signal_id for p in found] == [dry.signal_id]


def test_the_other_direction_of_the_day_is_its_own_pair():
    up, down = made("20261127-1000-01"), made("20261127-1000-02", direction="DOWN")

    found = pairs([up, down, baseline_of(up), baseline_of(down)], None, VERSION)

    assert len(found) == 2


def test_an_earlier_signal_still_open_keeps_the_later_one_from_standing_in():
    open_one = made("20261127-1000-01", state="filled", exit_price=None)
    later = made("20261127-1100-02", hour=11)

    assert pairs([open_one, later, baseline_of(open_one), baseline_of(later)], None, VERSION) == []


def test_another_settings_version_is_left_out():
    rule = made("20261127-1000-01", settings_version="other")

    assert pairs([rule, baseline_of(rule)], None, VERSION) == []


def test_the_day_is_the_india_day():
    early = made("20261127-0100-01", hour=1)  # 01:00 in India is still the 26th in UTC

    assert pairs([early, baseline_of(early)], None, VERSION)[0].day == date(2026, 11, 27)


def _pairs(*per_day: tuple[int, float]) -> list[Pair]:
    found = []
    for day, (count, difference) in enumerate(per_day, start=1):
        found += [Pair(f"{day}-{n}", date(2026, 1, 1) + timedelta(days=day), difference, 0.0) for n in range(count)]
    return found


def test_an_interval_of_equal_differences_is_that_difference():
    assert interval(_pairs((1, 500.0), (1, 500.0), (1, 500.0))) == (500.0, 500.0)


def test_the_same_input_gives_the_same_interval():
    found = _pairs((3, 100.0), (2, -50.0), (4, 30.0), (1, 700.0))

    assert interval(found) == interval(found)


def test_whole_days_are_drawn_not_single_pairs():
    found = _pairs((100, 0.0), (1, 1000.0))

    assert interval(found) == (0.0, 1000.0)


def test_no_pairs_have_no_interval():
    with pytest.raises(ValueError):
        interval([])


def test_no_pairs_prove_nothing():
    found = evidence([], RATES)

    assert (found.count, found.mean, found.low, found.high, found.verdict) == (0, None, None, None, "UNPROVEN")


def test_below_the_needed_count_there_is_a_mean_but_no_interval():
    found = evidence(_pairs(*[(1, 500.0)] * (NEEDED - 1)), RATES)

    assert (found.count, found.mean, found.low, found.high, found.verdict) == (NEEDED - 1, 500.0, None, None, "UNPROVEN")


def test_enough_winning_pairs_after_charges_beat_the_baseline():
    found = evidence(_pairs(*[(1, 500.0)] * NEEDED), RATES)

    assert (found.count, found.low, found.high, found.verdict) == (NEEDED, 500.0, 500.0, "BEATS BASELINE")


def test_without_charges_even_a_clear_win_is_unproven():
    assert evidence(_pairs(*[(1, 500.0)] * NEEDED), None).verdict == "UNPROVEN"


def test_enough_pairs_that_lose_are_unproven():
    found = evidence(_pairs(*[(1, -500.0)] * NEEDED), RATES)

    assert (found.mean, found.verdict) == (-500.0, "UNPROVEN")


def test_an_interval_that_reaches_zero_is_unproven():
    found = evidence(_pairs(*[(1, 1000.0), (1, -1000.0)] * (NEEDED // 2)), RATES)

    assert found.low < 0 < found.high and found.verdict == "UNPROVEN"


@pytest.mark.parametrize("rule_state, baseline_state, lost", [
    ("unscored", "exited", 1), ("exited", "unscored", 1), ("exited", None, 1),
    ("exited", "exited", 0), ("exited", "expired", 0), ("expired", "exited", 0),
    ("filled", "exited", 0), ("exited", "filled", 0),
])
def test_left_out_counts_only_pairs_lost_to_missing_data(rule_state, baseline_state, lost):
    rule = made("20261127-1000-01", state=rule_state)
    others = [] if baseline_state is None else [baseline_of(rule, state=baseline_state)]

    assert left_out([rule, *others], VERSION) == lost


def test_left_out_counts_one_signal_per_day_and_direction_of_this_version():
    first = made("20261127-1000-01", state="unscored")
    later = made("20261127-1100-02", hour=11, state="unscored")
    old = made("20261126-1000-01", day=26, state="unscored", settings_version="other")

    assert left_out([first, later, old], VERSION) == 1
