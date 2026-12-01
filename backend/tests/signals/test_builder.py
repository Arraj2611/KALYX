"""The priced signal draft and the risk check. A person trades by hand from these numbers, so prices are compared
exactly. Nothing here uses the network or reads ``backend/.env``."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.options.picker import PickRules
from app.signals import builder
from app.signals.builder import Draft, RiskState, block_reason, build
from app.signals.models import Contract, Quote
from app.signals.proposer import Proposal
from app.signals.settings import load_settings
from app.signals.snapshot import Snapshot

S = load_settings(Path(__file__).resolve().parents[2] / "config" / "signals.yaml")
ANY_DELTA = replace(S, delta_low=0.01, delta_high=0.99)  # for tests of prices, not of the contract choice

IST = ZoneInfo("Asia/Kolkata")
EXPIRY = date(2026, 12, 1)  # a Tuesday
INDEX = 25690.0
Row = tuple[Contract, Quote]


def ist(month: int, day: int, clock: str) -> datetime:
    """A moment of 2026 given in India time, as UTC."""
    return datetime.combine(date(2026, month, day), time.fromisoformat(clock), tzinfo=IST).astimezone(timezone.utc)


NOW = ist(11, 27, "10:35")  # a Friday

up_proposal = Proposal("UP", 25610.0, "closed above the opening range", ist(11, 27, "10:25"))
down_proposal = Proposal("DOWN", 25770.0, "closed below the opening range", ist(11, 27, "10:25"))


def row(strike: float, kind: str, offer: float, at: datetime = NOW, tick: float = 0.05, **changed) -> Row:
    """One contract and its quote, traded just before ``at``: best sell at ``offer``, best buy 0.10 below it."""
    symbol = f"NIFTY26D01{strike:.0f}{kind}"
    values = dict(
        symbol=symbol, last_price=offer, bid=round(offer - 0.10, 2), ask=offer, bid_qty=650.0, ask_qty=325.0,
        open_interest=50_000.0, volume=9_000.0, last_trade_time=at - timedelta(seconds=5), received_at=at,
    )
    values.update(changed)
    return Contract(symbol, kind, float(strike), EXPIRY, 65, tick), Quote(**values)


def snapshot(*rows: Row, index=INDEX, at: datetime = NOW) -> Snapshot:
    return Snapshot(
        taken_at=at,
        index_price=index,
        candles=(),
        expiry=EXPIRY,
        contracts=tuple(contract for contract, _ in rows),
        quotes={quote.symbol: quote for _, quote in rows},
        greeks={},
        errors=(),
    )


def snapshot_with_ask(ask: float, tick: float = 0.05) -> Snapshot:
    """A call and a put, each offered at ``ask``."""
    return snapshot(row(25800, "CE", ask, tick=tick), row(25600, "PE", ask, tick=tick))


def draft(settings=S) -> Draft:
    built = build(snapshot_with_ask(140.55), up_proposal, NOW, settings)
    assert isinstance(built, Draft)
    return built


# --- prices -------------------------------------------------------------------------------------------------------


def test_prices_from_the_live_example():          # ask 140.55, tick 0.05, lot 65
    d = build(snapshot_with_ask(140.55), up_proposal, NOW, S)
    assert (d.limit, d.stop, d.target) == (140.55, 91.35, 238.95)
    assert d.premium_total == pytest.approx(9135.75) and d.loss_at_stop == pytest.approx(3198.0)
    assert d.quantity == 65 and d.valid_until == NOW + timedelta(seconds=180)


def test_a_draft_carries_the_contract_and_the_plan():
    d = draft()

    assert (d.direction, d.symbol, d.expiry, d.strike, d.side) == ("UP", "NIFTY26D0125800CE", EXPIRY, 25800.0, "BUY")
    assert d.invalidation == 25610.0 and d.lot_size == d.quantity == 65
    assert d.time_stop == ist(11, 27, "15:10")
    assert d.valid_until.utcoffset() == d.time_stop.utcoffset() == timedelta(0)
    assert 0.30 <= d.delta <= 0.55 and d.iv > 0
    assert d.spread_pct == pytest.approx(0.10 / 140.50 * 100)
    assert d.reasons[0] == up_proposal.reason and len(d.reasons) == 3
    assert "delta" in d.reasons[1] and "spread" in d.reasons[2]


def test_times_are_utc_when_now_is_given_in_india_time():
    d = build(snapshot_with_ask(140.55), up_proposal, NOW.astimezone(IST), S)

    assert d.valid_until == NOW + timedelta(seconds=180) and d.valid_until.utcoffset() == timedelta(0)
    assert d.time_stop == ist(11, 27, "15:10") and d.time_stop.utcoffset() == timedelta(0)


@pytest.mark.parametrize("ask, limit, stop, target", [
    (140.55, 140.55, 91.35, 238.95),
    # The stop falls exactly on a tick, where plain float arithmetic lands a hair below and loses a tick.
    (51.0, 51.0, 33.15, 86.70),
    (102.0, 102.0, 66.30, 173.40),
    (107.0, 107.0, 69.55, 181.90),
    # A best sell off the tick goes to the nearest tick, down or up; stop and target follow from that limit.
    (140.57, 140.55, 91.35, 238.95),
    (140.58, 140.60, 91.35, 239.10),
])
def test_prices_are_exact_to_the_tick(ask, limit, stop, target):
    d = build(snapshot_with_ask(ask), up_proposal, NOW, ANY_DELTA)

    assert (d.limit, d.stop, d.target) == (limit, stop, target)


def test_the_target_is_rounded_to_the_nearest_tick():
    one_and_a_third = replace(ANY_DELTA, target_r=1.333)  # 140.55 + 1.333 * 49.20 = 206.1336

    assert build(snapshot_with_ask(140.55), up_proposal, NOW, one_and_a_third).target == 206.15


def test_stop_target_and_validity_come_from_settings():
    changed = replace(S, stop_pct=0.20, target_r=3.0, valid_seconds=60, exit_at=time(15, 0))

    d = draft(changed)

    assert (d.stop, d.target) == (112.40, 225.00)  # 112.44 down to the tick; 140.55 + 3 * 28.15
    assert d.valid_until == NOW + timedelta(seconds=60) and d.time_stop == ist(11, 27, "15:00")


def test_money_is_for_the_whole_lot():
    d = draft()

    assert (d.premium_total, d.loss_at_stop) == (9135.75, 3198.0)


@pytest.mark.parametrize("tick", [100.0, 200.0])  # either way 35% below the limit is under one tick
def test_a_stop_that_rounds_to_nothing_gives_a_reason_not_a_signal(tick):
    assert build(snapshot_with_ask(140.55, tick=tick), up_proposal, NOW, ANY_DELTA) == "stop_not_usable"


# --- the contract -------------------------------------------------------------------------------------------------


def test_up_picks_a_call_down_picks_a_put():
    snap = snapshot_with_ask(140.55)

    up = build(snap, up_proposal, NOW, S)
    down = build(snap, down_proposal, NOW, S)

    assert (up.direction, up.symbol, up.strike) == ("UP", "NIFTY26D0125800CE", 25800.0) and up.delta > 0
    assert (down.direction, down.symbol, down.strike) == ("DOWN", "NIFTY26D0125600PE", 25600.0) and down.delta < 0
    assert down.invalidation == 25770.0 and down.side == "BUY"
    assert down.stop < down.limit < down.target  # a bought put is priced like a bought call


@pytest.mark.parametrize("changed", [
    {"bid": None},
    {"ask": None},
    {"bid": None, "ask": None},
    {"last_trade_time": NOW - timedelta(seconds=121)},
    {"last_trade_time": None},
])
def test_no_depth_gives_a_reason_not_a_signal(changed):
    snap = snapshot(row(25800, "CE", 140.55, **changed))

    assert build(snap, up_proposal, NOW, S) == "no_usable_contract"


def test_a_snapshot_without_quotes_has_no_usable_contract():
    assert build(snapshot(), up_proposal, NOW, S) == "no_usable_contract"


@pytest.mark.parametrize("missing", ["last_price", "open_interest", "volume"])
def test_a_quote_lacking_a_value_never_reaches_the_picker(missing):
    lacking = row(25800, "CE", 140.55, **{missing: None})
    complete = row(25850, "CE", 115.0)

    assert build(snapshot(lacking), up_proposal, NOW, S) == "no_usable_contract"
    # Nearer the delta target than the complete one, yet left out.
    assert build(snapshot(lacking, complete), up_proposal, NOW, S).strike == 25850.0


@pytest.mark.parametrize("changed, reason", [
    ({"bid": 120.0}, "spread_too_wide"),
    ({"open_interest": 999.0}, "no_liquid_contract"),
    ({"volume": 99.0}, "no_liquid_contract"),
])
def test_wide_spread_low_open_interest_and_low_volume_are_rejected_with_the_picker_reason(changed, reason):
    snap = snapshot(row(25800, "CE", 140.55, **changed))

    assert build(snap, up_proposal, NOW, S) == reason


@pytest.mark.parametrize("changed, reason", [
    ({"min_open_interest": 50_001.0}, "no_liquid_contract"),
    ({"min_volume": 9_001.0}, "no_liquid_contract"),
    ({"max_spread_pct": 0.05}, "spread_too_wide"),
    ({"delta_low": 0.50, "target_delta": 0.52}, "no_contract_in_delta_band"),
    ({"delta_high": 0.35, "target_delta": 0.32}, "no_contract_in_delta_band"),
    ({"min_days_to_expiry": 10.0}, "expiry_too_close"),
])
def test_each_contract_rule_comes_from_settings(changed, reason):
    assert build(snapshot_with_ask(140.55), up_proposal, NOW, replace(S, **changed)) == reason


def test_the_target_delta_comes_from_settings():
    snap = snapshot(row(25750, "CE", 165.0), row(25850, "CE", 115.0))  # deltas about 0.47 and 0.38

    assert build(snap, up_proposal, NOW, replace(S, target_delta=0.47)).strike == 25750.0
    assert build(snap, up_proposal, NOW, replace(S, target_delta=0.38)).strike == 25850.0


def test_the_picker_is_given_every_rule_and_the_time_to_todays_exit(monkeypatch):
    asked = {}
    real = builder.pick_contract

    def spy(chain, direction, spot, now, horizon_days, rules):
        asked.update(direction=direction, spot=spot, now=now, horizon_days=horizon_days, rules=rules)
        return real(chain, direction, spot, now, horizon_days, rules)

    monkeypatch.setattr(builder, "pick_contract", spy)
    draft()

    assert asked["direction"] == "UP" and asked["spot"] == INDEX and asked["now"] == NOW
    assert asked["horizon_days"] == pytest.approx((4 * 3600 + 35 * 60) / 86400)  # 10:35 to 15:10
    assert asked["rules"] == PickRules(
        min_days_to_expiry=1.0, allow_expiry_day=False, delta_low=0.30, delta_high=0.55, target_delta=0.40,
        max_spread_pct=5.0, min_open_interest=1000, min_volume=100,
    )


def test_monday_afternoon_may_use_tuesday_expiry():
    monday = ist(11, 30, "14:45")  # about 1.03 days before the Tuesday close
    snap = snapshot(row(25750, "CE", 55.0, at=monday), at=monday)

    built = build(snap, up_proposal, monday, S)

    assert isinstance(built, Draft) and built.expiry == EXPIRY


def test_the_expiry_day_itself_is_skipped():
    tuesday = ist(12, 1, "10:00")
    snap = snapshot(row(25750, "CE", 55.0, at=tuesday), at=tuesday)

    assert build(snap, up_proposal, tuesday, S) == "expiry_too_close"


# --- a proposal that is already wrong, or too late ----------------------------------------------------------------


@pytest.mark.parametrize("proposal, index", [
    (up_proposal, 25610.0),
    (up_proposal, 25609.95),
    (down_proposal, 25770.0),
    (down_proposal, 25770.05),
    (up_proposal, None),
    (down_proposal, None),
])
def test_a_proposal_already_at_or_past_its_invalidation_is_rejected(proposal, index):
    snap = replace(snapshot_with_ask(140.55), index_price=index)

    assert build(snap, proposal, NOW, S) == "already_invalid"


@pytest.mark.parametrize("proposal, index", [(up_proposal, 25610.05), (down_proposal, 25769.95)])
def test_an_index_just_short_of_the_invalidation_still_builds(proposal, index):
    snap = replace(snapshot_with_ask(140.55), index_price=index)

    assert isinstance(build(snap, proposal, NOW, ANY_DELTA), Draft)


@pytest.mark.parametrize("clock", ["15:10", "15:10:01", "16:00"])
def test_from_the_time_exit_on_there_is_no_signal(clock):
    late = ist(11, 27, clock)
    snap = snapshot(row(25800, "CE", 140.55, at=late), at=late)

    assert build(snap, up_proposal, late, S) == "past_time_exit"


def test_just_before_the_time_exit_a_draft_is_still_built():
    late = ist(11, 27, "15:09:59")
    snap = snapshot(row(25800, "CE", 140.55, at=late), at=late)

    assert isinstance(build(snap, up_proposal, late, ANY_DELTA), Draft)


# --- the risk check -----------------------------------------------------------------------------------------------

LIMITED = replace(S, max_premium=10_000.0, daily_loss_stop=20_000.0)
CLEAR = RiskState(
    kill_on=False, open_signal=False, owner_position_open=False, published_today=0, alerts_ok=True, loss_today=0.0
)

# In order of priority: the code, then what in the state or the settings sets it off.
BLOCKS = [
    ("kill_switch", {"kill_on": True}, {}),
    ("signal_open", {"open_signal": True}, {}),
    ("owner_position_open", {"owner_position_open": True}, {}),
    ("daily_signal_limit", {"published_today": 3}, {}),
    ("alerts_unavailable", {"alerts_ok": False}, {}),
    ("premium_over_limit", {}, {"max_premium": 9_000.0}),  # the draft's premium is 9135.75
    ("daily_loss_stop", {"loss_today": 20_000.0}, {}),
]


def test_a_clear_state_is_not_blocked():
    assert block_reason(draft(), CLEAR, LIMITED) is None


@pytest.mark.parametrize("position", range(len(BLOCKS)), ids=[code for code, _, _ in BLOCKS])
def test_each_block_reason(position):
    code, state, settings = BLOCKS[position]
    alone = block_reason(draft(), replace(CLEAR, **state), replace(LIMITED, **settings))

    later_state, later_settings = {}, {}
    for _, more_state, more_settings in BLOCKS[position:]:
        later_state.update(more_state)
        later_settings.update(more_settings)
    first = block_reason(draft(), replace(CLEAR, **later_state), replace(LIMITED, **later_settings))

    assert alone == first == code


@pytest.mark.parametrize("published, expected", [(2, None), (3, "daily_signal_limit"), (4, "daily_signal_limit")])
def test_the_daily_signal_limit_counts_published_signals(published, expected):
    assert block_reason(draft(), replace(CLEAR, published_today=published), S) == expected


@pytest.mark.parametrize("limit, expected", [
    (9135.80, None),
    (9135.75, None),  # equal to the limit is allowed
    (9135.70, "premium_over_limit"),
    (3200.0, "premium_over_limit"),  # above the loss at the stop, yet the full premium is what counts
])
def test_the_premium_limit_is_compared_with_the_full_premium(limit, expected):
    assert block_reason(draft(), CLEAR, replace(S, max_premium=limit)) == expected


@pytest.mark.parametrize("lost, stop, expected", [
    (0.0, 20_000.0, None),
    (10_864.25, 20_000.0, None),  # headroom exactly the premium of 9135.75: reaching the stop is allowed
    (10_864.26, 20_000.0, "daily_loss_stop"),  # one paisa less
    (0.0, 9_135.75, None),
    (0.0, 9_135.74, "daily_loss_stop"),
    (20_000.0, 20_000.0, "daily_loss_stop"),  # already at the stop
    (20_000.01, 20_000.0, "daily_loss_stop"),
    (0.1 + 0.2, 9_136.05, None),  # a float sum a hair above 0.30 counts as 0.30
])
def test_the_daily_loss_stop_counts_the_full_premium_of_the_new_signal(lost, stop, expected):
    assert block_reason(draft(), replace(CLEAR, loss_today=lost), replace(S, daily_loss_stop=stop)) == expected


@pytest.mark.parametrize("lost, expected", [(4999.99, None), (4999.999999999999, "daily_loss_stop")])
def test_a_loss_is_compared_to_the_paisa(lost, expected):
    free = replace(draft(), premium_total=0.0)  # so that only the loss already made can reach the stop

    assert block_reason(free, replace(CLEAR, loss_today=lost), replace(S, daily_loss_stop=5000.0)) == expected


def test_unset_limits_never_block():
    assert S.max_premium is None and S.daily_loss_stop is None
    huge = replace(draft(), premium_total=1e12, loss_at_stop=1e12)

    assert block_reason(huge, replace(CLEAR, loss_today=1e12), S) is None
