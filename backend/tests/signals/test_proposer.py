"""The opening-range entry rule and its paired random-side baseline."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.signals.models import Candle
from app.signals.proposer import Proposal, baseline, propose
from app.signals.settings import load_settings

SETTINGS = load_settings(Path(__file__).resolve().parents[2] / "config" / "signals.yaml")

IST = ZoneInfo("Asia/Kolkata")
TODAY = date(2026, 11, 27)
YESTERDAY = date(2026, 11, 26)

# The opening range of every test that does not say otherwise.
RANGE_HIGH = 24050.0
RANGE_LOW = 23950.0


def at(hhmm: str, day: date = TODAY) -> datetime:
    """An India time as the aware UTC the signal wing uses. ``hhmm`` may carry seconds."""
    return datetime.combine(day, time.fromisoformat(hhmm), tzinfo=IST).astimezone(timezone.utc)


def candle(hhmm: str, close: float, high: float = None, low: float = None, day: date = TODAY) -> Candle:
    high = close if high is None else high
    low = close if low is None else low
    return Candle(start=at(hhmm, day), open=close, high=high, low=low, close=close)


def earlier(level: float = 24000.0, bars: int = 20) -> list[Candle]:
    """The last ``bars`` candles of the previous session, all closing at ``level``."""
    last = at("15:25", YESTERDAY)
    return [
        Candle(start=last - timedelta(minutes=5 * back), open=level, high=level, low=level, close=level)
        for back in range(bars - 1, -1, -1)
    ]


def opening_range() -> list[Candle]:
    return [
        candle("09:15", 24000.0, high=RANGE_HIGH, low=23980.0),
        candle("09:20", 24000.0, high=24020.0, low=RANGE_LOW),
        candle("09:25", 24000.0, high=24010.0, low=23990.0),
    ]


def market(*today: Candle, level: float = 24000.0) -> list[Candle]:
    return earlier(level) + opening_range() + list(today)


def decide(candles, hhmm: str, proposed=()):
    return propose(candles, at(hhmm), set(proposed), SETTINGS)


# --- the breakout -------------------------------------------------------------------------------------------------


def test_first_close_above_range_and_average_proposes_up_with_range_low_as_invalidation():
    proposal = decide(market(candle("09:30", 24060.0)), "09:35")

    assert isinstance(proposal, Proposal)
    assert proposal.direction == "UP"
    assert proposal.invalidation == RANGE_LOW
    assert proposal.candle_start == at("09:30")
    assert "24060.00" in proposal.reason and "24050.00" in proposal.reason


def test_first_close_below_range_and_average_proposes_down_with_range_high_as_invalidation():
    proposal = decide(market(candle("09:30", 23940.0)), "09:35")

    assert isinstance(proposal, Proposal)
    assert proposal.direction == "DOWN"
    assert proposal.invalidation == RANGE_HIGH
    assert proposal.candle_start == at("09:30")
    assert "23940.00" in proposal.reason and "23950.00" in proposal.reason


@pytest.mark.parametrize("position", [0, 1, 2])
def test_the_range_is_the_high_and_low_of_all_three_opening_candles(position):
    opening = [candle(hhmm, 24000.0, high=24010.0, low=23990.0) for hhmm in ("09:15", "09:20", "09:25")]
    opening[position] = replace(opening[position], high=24200.0, low=23800.0)
    inside = earlier() + opening + [candle("09:30", 24150.0)]
    outside = earlier() + opening + [candle("09:30", 24201.0)]

    assert decide(inside, "09:35") == "no_breakout"
    assert decide(outside, "09:35").invalidation == 23800.0


def test_the_breakout_candle_does_not_widen_the_range():
    proposal = decide(market(candle("09:30", 24060.0, high=24300.0, low=23700.0)), "09:35")

    assert (proposal.direction, proposal.invalidation) == ("UP", RANGE_LOW)


@pytest.mark.parametrize("close", [RANGE_HIGH, RANGE_LOW])
def test_a_close_exactly_at_the_edge_of_the_range_does_not_propose(close):
    assert decide(market(candle("09:30", close)), "09:35") == "no_breakout"


def test_a_wick_beyond_the_range_without_a_close_does_not_propose():
    candles = market(candle("09:30", 24040.0, high=24200.0, low=23800.0))

    assert decide(candles, "09:35") == "no_breakout"


def test_close_above_range_but_below_average_does_not_propose():
    candles = market(candle("09:30", 24060.0), level=24500.0)

    assert decide(candles, "09:35") == "no_breakout"


def test_close_below_range_but_above_average_does_not_propose():
    candles = market(candle("09:30", 23940.0), level=23500.0)

    assert decide(candles, "09:35") == "no_breakout"


def test_a_later_close_that_is_the_first_to_clear_the_average_too_is_proposed():
    candles = earlier(24100.0) + opening_range() + [candle("09:30", 24060.0), candle("09:35", 24120.0)]

    assert decide(candles, "09:35") == "no_breakout"
    assert decide(candles, "09:40").candle_start == at("09:35")


# --- the average --------------------------------------------------------------------------------------------------


def test_average_uses_candles_from_the_previous_session():
    today = opening_range() + [candle("09:30", 24060.0)]

    assert decide(earlier(23900.0) + today, "09:35").direction == "UP"
    assert decide(earlier(24500.0) + today, "09:35") == "no_breakout"


def test_the_average_is_of_the_last_20_closes_including_the_candle_being_judged():
    # With the breakout candle, the window holds it, the 3 opening candles and 16 earlier ones. A far higher 17th
    # earlier candle would lift the average above the close if it were counted.
    old = replace(earlier(bars=17)[0], close=90000.0)
    candles = [old] + earlier(bars=16) + opening_range() + [candle("09:30", 24060.0)]

    assert decide(candles, "09:35").direction == "UP"


def test_the_oldest_of_the_20_closes_is_counted():
    heavy = replace(earlier(bars=16)[0], close=90000.0)
    candles = [heavy] + earlier(bars=15) + opening_range() + [candle("09:30", 24060.0)]

    assert decide(candles, "09:35") == "no_breakout"


def test_fewer_than_20_candles_is_too_few_candles():
    today = opening_range() + [candle("09:30", 24060.0)]

    assert decide(earlier(bars=15) + today, "09:35") == "too_few_candles"  # 19
    assert decide(earlier(bars=16) + today, "09:35").direction == "UP"  # 20


def test_a_forming_candle_does_not_count_towards_the_20():
    candles = earlier(bars=16) + opening_range() + [candle("09:30", 24060.0)]

    assert decide(candles, "09:34") == "too_few_candles"


def test_a_candle_with_fewer_than_20_closes_behind_it_cannot_break_out():
    candles = earlier(bars=15) + opening_range() + [candle("09:30", 24060.0), candle("09:35", 24070.0)]

    assert decide(candles, "09:40").candle_start == at("09:35")


# --- which candles count ------------------------------------------------------------------------------------------


def test_a_candle_counts_only_once_it_is_completed():
    candles = market(candle("09:30", 24060.0))

    assert decide(candles, "09:34:59") == "no_breakout"
    assert decide(candles, "09:35").direction == "UP"


def test_a_forming_candle_neither_proposes_nor_makes_a_breakout_old():
    candles = market(candle("09:30", 24060.0), candle("09:35", 23000.0))

    assert decide(candles, "09:37").candle_start == at("09:30")


def test_unsorted_and_duplicated_candles_give_the_same_answer():
    candles = market(candle("09:30", 24040.0), candle("09:35", 24060.0))
    jumbled = list(reversed(candles)) + candles[::2]

    assert decide(jumbled, "09:40") == decide(candles, "09:40")
    assert decide(jumbled, "09:40").candle_start == at("09:35")


def test_duplicates_do_not_make_up_the_20_candles():
    candles = earlier(bars=15) + opening_range() + [candle("09:30", 24060.0)]

    assert decide(candles + candles, "09:35") == "too_few_candles"


def test_of_two_copies_of_a_candle_the_later_one_is_used():
    candles = market(candle("09:30", 24040.0), candle("09:30", 24060.0))

    assert decide(candles, "09:35").direction == "UP"


def test_yesterdays_candles_neither_break_out_nor_make_up_the_range():
    breakout_yesterday = earlier() + [candle("09:30", 25000.0, day=YESTERDAY)]
    range_yesterday = [replace(c, start=c.start - timedelta(days=1)) for c in opening_range()]

    assert decide(breakout_yesterday + opening_range(), "09:30") == "no_breakout"
    assert decide(earlier() + range_yesterday, "09:30") == "range_not_complete"


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_any_missing_opening_candle_is_range_not_complete(missing):
    opening = opening_range()
    del opening[missing]
    candles = earlier() + opening + [candle("09:30", 24060.0)]

    assert decide(candles, "09:35") == "range_not_complete"


def test_range_not_complete_is_reported_before_too_few_candles():
    assert decide(opening_range()[:2], "09:30") == "range_not_complete"
    assert decide(opening_range(), "09:30") == "too_few_candles"


def test_no_candles_at_all_is_range_not_complete():
    assert decide([], "10:00") == "range_not_complete"


# --- one per side, and only fresh ones ----------------------------------------------------------------------------


def test_second_breakout_same_side_is_already_proposed():
    candles = market(candle("09:30", 24060.0), candle("09:35", 24000.0), candle("09:40", 24080.0))

    assert decide(candles, "09:45", proposed={"UP"}) == "already_proposed"


def test_the_breakout_just_proposed_is_already_proposed():
    assert decide(market(candle("09:30", 24060.0)), "09:36", proposed={"UP"}) == "already_proposed"


def test_a_proposal_on_the_other_side_does_not_stop_this_one():
    assert decide(market(candle("09:30", 24060.0)), "09:35", proposed={"DOWN"}).direction == "UP"


def test_with_a_side_proposed_and_nothing_qualifying_there_is_no_breakout():
    assert decide(market(candle("09:30", 24000.0)), "09:35", proposed={"UP", "DOWN"}) == "no_breakout"


@pytest.mark.parametrize("later_close", [24000.0, 24080.0])
def test_a_breakout_that_closed_earlier_than_the_last_completed_candle_is_missed_breakout(later_close):
    candles = market(candle("09:30", 24060.0), candle("09:35", later_close))

    assert decide(candles, "09:40") == "missed_breakout"


@pytest.mark.parametrize("proposed", [set(), {"UP"}])
def test_the_other_side_is_proposed_when_one_side_is_unusable(proposed):
    candles = market(candle("09:30", 24060.0), candle("09:35", 23900.0))

    proposal = decide(candles, "09:40", proposed=proposed)

    assert (proposal.direction, proposal.candle_start) == ("DOWN", at("09:35"))


def test_the_up_side_is_proposed_when_the_down_side_was_missed():
    candles = market(candle("09:30", 23900.0), candle("09:35", 24100.0))

    assert decide(candles, "09:40").direction == "UP"


def test_with_both_sides_unusable_the_later_breakout_gives_the_reason():
    up_then_down = market(candle("09:30", 24060.0), candle("09:35", 23900.0), candle("09:40", 24000.0))
    down_then_up = market(candle("09:30", 23900.0), candle("09:35", 24100.0), candle("09:40", 24000.0))

    assert decide(up_then_down, "09:45", proposed={"UP"}) == "missed_breakout"
    assert decide(up_then_down, "09:45", proposed={"DOWN"}) == "already_proposed"
    assert decide(down_then_up, "09:45", proposed={"UP"}) == "already_proposed"
    assert decide(down_then_up, "09:45", proposed={"DOWN"}) == "missed_breakout"


# --- a stale feed -------------------------------------------------------------------------------------------------


def test_a_breakout_candle_that_ended_10_minutes_ago_is_still_proposed():
    assert decide(market(candle("09:30", 24060.0)), "09:45").direction == "UP"


def test_a_breakout_on_a_stale_feed_is_missed_breakout():
    assert decide(market(candle("09:30", 24060.0)), "09:45:01") == "missed_breakout"


def test_a_stale_feed_with_no_breakout_is_no_breakout():
    assert decide(market(candle("09:30", 24000.0)), "11:00") == "no_breakout"


def test_a_stale_feed_keeps_an_earlier_proposal_as_already_proposed():
    assert decide(market(candle("09:30", 24060.0)), "11:00", proposed={"UP"}) == "already_proposed"


# --- entry hours --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("hhmm", ["09:20", "09:29:59", "14:45:01", "15:00"])
def test_before_0930_and_after_1445_nothing_is_proposed(hhmm):
    candles = market(candle("09:30", 24060.0))

    assert decide(candles, hhmm) == "outside_entry_hours"


def test_outside_entry_hours_is_reported_before_anything_about_the_candles():
    assert decide([], "09:00") == "outside_entry_hours"


def test_the_first_and_last_moments_of_the_entry_hours_are_inside():
    last = earlier() + opening_range() + [candle("14:40", 24060.0)]

    assert decide(market(), "09:30") == "no_breakout"
    assert decide(last, "14:45").direction == "UP"


def test_now_may_be_given_in_any_time_zone():
    now = at("09:35").astimezone(IST)

    assert propose(market(candle("09:30", 24060.0)), now, set(), SETTINGS).direction == "UP"


# --- the baseline -------------------------------------------------------------------------------------------------

UP = Proposal(direction="UP", invalidation=23950.0, reason="rule", candle_start=at("09:30"))
DOWN = Proposal(direction="DOWN", invalidation=24050.0, reason="rule", candle_start=at("09:30"))
DAYS = [date(2026, 12, 1) + timedelta(days=offset) for offset in range(12)]


@pytest.mark.parametrize("proposal", [UP, DOWN])
def test_baseline_is_repeatable_and_mirrors_the_distance(proposal):
    index = 24062.5
    distance = abs(index - proposal.invalidation)

    for day in DAYS:
        paired = baseline(proposal, index, day, 20261127)

        assert paired == baseline(proposal, index, day, 20261127)
        assert paired.invalidation == (index - distance if paired.direction == "UP" else index + distance)
        assert paired.candle_start == proposal.candle_start
        assert paired.reason.startswith("baseline")


@pytest.mark.parametrize(("proposal", "sides"), [(UP, "DUDUDUDUDDDU"), (DOWN, "UUDDDUUUDUUU")])
def test_baseline_side_is_the_same_in_every_process(proposal, sides):
    # Written out, so anything that varies between processes (such as hash()) fails here.
    assert "".join(baseline(proposal, 24000.0, day, 20261127).direction[0] for day in DAYS) == sides


def test_baseline_side_does_not_depend_on_prices():
    other = replace(UP, invalidation=100.0, reason="other", candle_start=at("11:00"))

    for day in DAYS:
        assert baseline(UP, 24000.0, day, 7).direction == baseline(other, 500.0, day, 7).direction


def test_baseline_side_changes_with_the_seed():
    one = [baseline(UP, 24000.0, day, 1).direction for day in DAYS]
    two = [baseline(UP, 24000.0, day, 2).direction for day in DAYS]

    assert one != two
