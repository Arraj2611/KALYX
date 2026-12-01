"""Replay runner: a day of price points plus recorded model outputs gives the same run record every time."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

import harness.replay as replay_module
from harness.cassette import Cassette, CassetteRouter, MissingCassetteEntry
from harness.clock import ControlledClock
from harness.fixtures import plumbing_day, write_stub_prompts
from harness.replay import PricePoint, ReplayDataError, ReplayRunError, RunRecord, replay

REFLECTION = json.dumps(
    {"reflection": "Breakout failed.", "learning": "Cut failed breakouts fast.", "tags": ["breakout"], "pattern": "failed_breakout"}
)


def signal(kind, confidence=0.8, stoploss=90.0, target=120.0):
    return json.dumps(
        {"signal": kind, "confidence": confidence, "reasoning": f"{kind} setup", "entry_price": 99.5, "stoploss": stoploss, "target": target}
    )


class ScriptedAnalyst:
    """Stands in for LLMRouter: BUY on the first analyst call, HOLD afterwards; a fixed reflection for the memory agent."""

    def __init__(self):
        self.analyst_calls = 0

    def register_model(self, name, model):
        pass

    async def generate(self, prompt, system_prompt="", tier="quick"):
        if "memory agent" in system_prompt:
            return REFLECTION
        self.analyst_calls += 1
        if self.analyst_calls == 1:
            return signal("BUY")
        return signal("HOLD", confidence=0.5, stoploss=None, target=None)

    async def generate_with_model(self, prompt, system_prompt, model_name):
        raise AssertionError("debate is off in the plumbing day")

    async def aclose(self):
        pass


def cassette_router(path, mode, inner=None):
    return CassetteRouter(Cassette(path), mode, quick_model="m", deep_model="m", inner=inner)


@pytest.fixture
def prompts(tmp_path):
    return write_stub_prompts(tmp_path / "prompts")


@pytest.fixture
def recorded(tmp_path, prompts):
    """The plumbing day recorded once through the scripted analyst."""
    path = tmp_path / "day.cassette.jsonl"

    async def go():
        return await replay(plumbing_day(), cassette_router(path, "live", ScriptedAnalyst()), prompts_dir=prompts)

    return path, go


@pytest.mark.asyncio
async def test_plumbing_day_replays_identically_twice_from_cassettes(recorded, prompts):
    path, record_once = recorded
    first = await record_once()

    second = await replay(plumbing_day(), cassette_router(path, "cassette"), prompts_dir=prompts)
    third = await replay(plumbing_day(), cassette_router(path, "cassette"), prompts_dir=prompts)

    assert [d["signal"] for d in first.decisions if d["action"] == "executed"] == ["BUY", "EXIT"]
    assert second.digest() == third.digest() == first.digest()
    assert second == third == first


@pytest.mark.asyncio
async def test_plumbing_day_enters_once_and_stops_out(recorded):
    _, record_once = recorded

    record = await record_once()

    executed = [d for d in record.decisions if d["action"] == "executed"]
    assert [(d["signal"], d["exit_reason"]) for d in executed] == [("BUY", None), ("EXIT", "stop_loss")]
    assert record.final_positions == ()
    assert record.realised_pnl < 0
    assert record.data_class == "plumbing_only"


@pytest.mark.asyncio
async def test_replay_in_cassette_mode_fails_when_a_prompt_changed(recorded, tmp_path):
    path, record_once = recorded
    await record_once()
    changed = write_stub_prompts(tmp_path / "changed", text="You are the {name} agent, now with new instructions.")

    with pytest.raises(MissingCassetteEntry):
        await replay(plumbing_day(), cassette_router(path, "cassette"), prompts_dir=changed)


@pytest.mark.asyncio
async def test_replay_refuses_bad_specs(tmp_path, prompts):
    spec = plumbing_day()
    router = cassette_router(tmp_path / "unused.jsonl", "cassette")

    with pytest.raises(ReplayDataError):
        await replay(replace(spec, start=spec.end, end=spec.start), router, prompts_dir=prompts)
    with pytest.raises(ReplayDataError):
        await replay(replace(spec, end=spec.start), router, prompts_dir=prompts)
    with pytest.raises(ReplayDataError):
        await replay(replace(spec, step=timedelta(0)), router, prompts_dir=prompts)
    with pytest.raises(ReplayDataError):
        await replay(replace(spec, step=timedelta(minutes=-1)), router, prompts_dir=prompts)
    late_only = {"NIFTY": tuple(p for p in spec.prices["NIFTY"] if p.time > spec.start)}
    with pytest.raises(ReplayDataError):
        await replay(replace(spec, prices=late_only), router, prompts_dir=prompts)
    with pytest.raises(ReplayDataError):
        await replay(replace(spec, symbols=("NIFTY", "RELIANCE")), router, prompts_dir=prompts)


@pytest.mark.asyncio
async def test_replay_never_reads_prices_after_the_clock(tmp_path, prompts, monkeypatch):
    spec = plumbing_day()
    future = PricePoint(spec.start + timedelta(minutes=20), 1.0)  # a crash that only exists after the 04:15 step
    spec = replace(spec, prices={"NIFTY": tuple(sorted(spec.prices["NIFTY"] + (future,), key=lambda p: p.time))})
    clocks, seen = [], []

    class SpyClock(ControlledClock):
        def __init__(self, start):
            super().__init__(start)
            clocks.append(self)

    class SpyAdapter(replay_module.PaperAdapter):
        def __init__(self, config=None, price_source=None):
            async def spy(symbols):
                prices = await price_source(symbols)
                seen.append((clocks[0](), dict(prices)))
                return prices

            super().__init__(config, price_source=spy)

    monkeypatch.setattr(replay_module, "ControlledClock", SpyClock)
    monkeypatch.setattr(replay_module, "PaperAdapter", SpyAdapter)

    await replay(spec, cassette_router(tmp_path / "c.jsonl", "live", ScriptedAnalyst()), prompts_dir=prompts)

    assert seen
    points = spec.prices["NIFTY"]
    for moment, prices in seen:
        visible = [p for p in points if p.time <= moment]
        assert prices["NIFTY"] == visible[-1].price, f"at {moment} the pod saw a price from the future"
    assert any(m < future.time for m, _ in seen) and any(m >= future.time for m, _ in seen)


@pytest.mark.asyncio
async def test_run_record_excludes_ids_and_timestamps(recorded):
    _, record_once = recorded

    record = await record_once()

    keys = {"symbol", "signal", "action", "skip_reason", "exit_reason", "confidence"}
    assert record.decisions and all(set(row) == keys for row in record.decisions)
    blob = json.dumps(record.__dict__, default=str)
    assert "PAPER-" not in blob and "2026-" not in blob
    assert len(record.digest()) == 64


@pytest.mark.asyncio
async def test_digest_differs_when_the_run_differs(recorded, prompts):
    path, record_once = recorded
    first = await record_once()

    other = replace(plumbing_day(), pod_config={**plumbing_day().pod_config, "note": "changed"})
    second = await replay(other, cassette_router(path, "cassette"), prompts_dir=prompts)

    assert first.config_hash != second.config_hash and first.digest() != second.digest()


@pytest.mark.asyncio
async def test_replay_registers_the_run_with_a_ledger(recorded, prompts):
    path, record_once = recorded
    await record_once()

    class FakeLedger:
        def __init__(self):
            self.calls = []

        def register(self, record, *, level, label):
            self.calls.append((record, level, label))

    ledger = FakeLedger()
    record = await replay(plumbing_day(), cassette_router(path, "cassette"), prompts_dir=prompts, ledger=ledger)

    assert isinstance(record, RunRecord)
    assert ledger.calls == [(record, "L3", plumbing_day().name)]


def test_plumbing_day_is_a_weekday_session_in_ist():
    from app.markets.calendar import MarketCalendar

    spec = plumbing_day()
    ist = timezone(timedelta(hours=5, minutes=30))
    calendar = MarketCalendar()
    assert spec.symbols == ("NIFTY",) and spec.data_class == "plumbing_only"
    assert spec.start.astimezone(ist).weekday() < 5 and spec.start.year >= 2026
    moment = spec.start
    while moment < spec.end:
        assert calendar.is_open("NSE", moment), f"{moment} is outside NSE hours"
        moment += spec.step


class FailingRouter(ScriptedAnalyst):
    """Raises a plain error (not a cassette miss) on the analyst's first call."""

    async def generate(self, prompt, system_prompt="", tier="quick"):
        if "analyst agent" in system_prompt:
            raise RuntimeError("model backend exploded")
        return await super().generate(prompt, system_prompt, tier)


@pytest.mark.asyncio
async def test_replay_raises_when_a_step_reports_errors(tmp_path, prompts):
    router = cassette_router(tmp_path / "c.jsonl", "live", FailingRouter())

    with pytest.raises(ReplayRunError, match="errors"):
        await replay(plumbing_day(), router, prompts_dir=prompts)


@pytest.mark.asyncio
async def test_replay_raises_when_a_memory_update_fails(tmp_path, prompts):
    class BadReflection(ScriptedAnalyst):
        async def generate(self, prompt, system_prompt="", tier="quick"):
            if "memory agent" in system_prompt:
                raise RuntimeError("reflection model down")
            return await super().generate(prompt, system_prompt, tier)

    router = cassette_router(tmp_path / "c.jsonl", "live", BadReflection())

    with pytest.raises(ReplayRunError, match="reflection model down"):
        await replay(plumbing_day(), router, prompts_dir=prompts)


@pytest.mark.asyncio
async def test_replay_refuses_a_window_outside_market_hours(tmp_path, prompts):
    spec = plumbing_day()
    night = timedelta(hours=12)  # 21:30 IST
    closed = replace(
        spec,
        start=spec.start + night,
        end=spec.end + night,
        prices={"NIFTY": tuple(PricePoint(p.time + night, p.price) for p in spec.prices["NIFTY"])},
    )

    with pytest.raises(ReplayDataError, match="market hours"):
        await replay(closed, cassette_router(tmp_path / "c.jsonl", "cassette"), prompts_dir=prompts)


@pytest.mark.asyncio
async def test_exit_row_is_stamped_with_the_controlled_clock_not_the_wall(recorded, monkeypatch):
    _, record_once = recorded
    spec = plumbing_day()
    stored = []
    real_rows = replay_module._decision_rows

    def spy(session):
        for row in session.query(replay_module.DecisionLog).filter_by(signal="EXIT").all():
            stored.append((row.timestamp, row.trade_context["timestamp"]))
        return real_rows(session)

    monkeypatch.setattr(replay_module, "_decision_rows", spy)

    await record_once()

    stop_step = spec.start + spec.step * 2  # the price drops through the stop at the third step
    (row_time, context_time), = stored
    assert datetime.fromisoformat(context_time) == stop_step
    assert row_time.replace(tzinfo=timezone.utc) == stop_step


def _with_debate(spec, **debate):
    config = {**spec.pod_config, "agents": {**spec.pod_config["agents"], "debate": {"enabled": True, **debate}}}
    return replace(spec, pod_config=config)


@pytest.mark.asyncio
@pytest.mark.parametrize("debate", [{}, {"anonymize": True}])
async def test_replay_refuses_debate_that_shuffles_its_arguments(tmp_path, prompts, debate):
    # debate.py calls random.shuffle when anonymize is true (the default), so judge prompts differ run to run.
    router = cassette_router(tmp_path / "unused.jsonl", "cassette")

    with pytest.raises(ReplayDataError, match="anonymize"):
        await replay(_with_debate(plumbing_day(), **debate), router, prompts_dir=prompts)


@pytest.mark.asyncio
async def test_replay_allows_debate_with_anonymize_explicitly_off(tmp_path, prompts):
    router = cassette_router(tmp_path / "unused.jsonl", "cassette")

    # Passes validation (the cassette is empty, so the run then stops on the first missing answer).
    with pytest.raises(MissingCassetteEntry):
        await replay(_with_debate(plumbing_day(), anonymize=False), router, prompts_dir=prompts)


@pytest.mark.asyncio
async def test_replay_refuses_a_router_whose_models_differ_from_the_config(tmp_path, prompts):
    router = CassetteRouter(Cassette(tmp_path / "unused.jsonl"), "cassette", quick_model="other", deep_model="m")

    with pytest.raises(ReplayDataError, match="other"):
        await replay(plumbing_day(), router, prompts_dir=prompts)
    router = CassetteRouter(Cassette(tmp_path / "unused.jsonl"), "cassette", quick_model="m", deep_model="x")
    with pytest.raises(ReplayDataError, match="deep_model"):
        await replay(plumbing_day(), router, prompts_dir=prompts)


@pytest.mark.asyncio
async def test_replay_accepts_a_router_whose_models_match_the_config(recorded, prompts):
    path, record_once = recorded
    await record_once()
    router = cassette_router(path, "cassette")

    assert (router.quick_model, router.deep_model) == ("m", "m")
    assert isinstance(await replay(plumbing_day(), router, prompts_dir=prompts), RunRecord)
