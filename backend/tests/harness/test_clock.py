"""The injectable clock, and the pod taking its time only from it."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.control.models  # noqa: F401
import app.data.models  # noqa: F401
from app.agents.pod import AgentPod
from app.brokers.paper.adapter import PaperAdapter
from app.data.database import Base
from app.decisions.models import DecisionAction, DecisionLog
from harness.clock import ControlledClock, system_clock

UTC = timezone.utc
HOLD = json.dumps(
    {"signal": "HOLD", "confidence": 0.5, "reasoning": "none", "entry_price": None, "stoploss": None, "target": None}
)


def make_pod(tmp_path, clock):
    defaults = tmp_path / "defaults"
    defaults.mkdir()
    for name in ("analyst", "bullish", "bearish", "judge", "memory", "strategist"):
        (defaults / f"{name}.md").write_text(f"You are the {name} agent.")
    config = {
        "broker": "paper",
        "mode": "paper",
        "config": {"initial_capital": 1_000_000, "slippage_pct": 0},
        "agents": {
            "enabled": True,
            "eval_interval_seconds": 60,
            "market_gate": False,
            "watched_symbols": ["NIFTY"],
            "debate": {"enabled": False},
            "guardian": {"max_loss_day": 50_000, "max_capital_pct": 80, "max_trades_day": 50, "min_confidence": 0.6},
            "llm": {"quick_model": "m", "deep_model": "m", "ollama_base_url": "http://localhost:11434"},
            "prompts_dir": str(tmp_path),
            "memory": {"recall_limit": 10},
        },
    }
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()

    async def prices(symbols):
        return {s: 100.0 for s in symbols}

    pod = AgentPod(
        account_name="paper_test",
        adapter=PaperAdapter(config["config"], price_source=prices),
        config=config,
        db=session,
        alert_service=MagicMock(),
        clock=clock,
    )
    pod.llm_router.generate = AsyncMock(return_value=HOLD)
    pod.llm_router.generate_with_model = AsyncMock(return_value=HOLD)
    pod.memory.recall = AsyncMock(return_value=[])
    return pod, session


def executed(session, symbol, at):
    session.add(
        DecisionLog(
            account_name="paper_test", symbol=symbol, signal="BUY", confidence=0.8, reasoning="r",
            market_state={}, action=DecisionAction.EXECUTED.value, timestamp=at,
        )
    )
    session.commit()


def test_system_clock_is_timezone_aware_utc():
    now = system_clock()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)


def test_controlled_clock_moves_only_forward_and_rejects_naive():
    start = datetime(2026, 3, 10, 4, 30, tzinfo=UTC)
    clock = ControlledClock(start)
    assert clock() == start

    clock.advance(timedelta(minutes=5))
    assert clock() == start + timedelta(minutes=5)
    clock.advance(timedelta(0))
    clock.set(start + timedelta(hours=1))
    assert clock() == start + timedelta(hours=1)
    clock.set(clock())  # not earlier than now: allowed

    with pytest.raises(ValueError):
        ControlledClock(datetime(2026, 3, 10, 4, 30))
    with pytest.raises(ValueError):
        clock.advance(timedelta(seconds=-1))
    with pytest.raises(ValueError):
        clock.set(start)  # earlier than now
    with pytest.raises(ValueError):
        clock.set(datetime(2030, 1, 1))  # naive
    assert clock() == start + timedelta(hours=1)


def test_pod_todays_decisions_uses_the_injected_clock(tmp_path):
    # 10:00 IST on 10 March 2026 = 04:30 UTC; the IST day began 09 March 18:30 UTC.
    clock = ControlledClock(datetime(2026, 3, 10, 4, 30, tzinfo=UTC))
    pod, session = make_pod(tmp_path, clock)
    executed(session, "TODAY", datetime(2026, 3, 9, 19, 0, tzinfo=UTC))      # 00:30 IST on the 10th
    executed(session, "YESTERDAY", datetime(2026, 3, 9, 18, 0, tzinfo=UTC))  # 23:30 IST on the 9th

    symbols = [d["symbol"] for d in pod._todays_decisions([]) if d["action"] == "executed"]

    assert symbols == ["TODAY"]


@pytest.mark.asyncio
async def test_pod_last_cycle_time_comes_from_the_injected_clock(tmp_path):
    clock = ControlledClock(datetime(2026, 3, 10, 4, 30, tzinfo=UTC))
    pod, _ = make_pod(tmp_path, clock)

    await pod.run_cycle()

    assert pod.get_status()["last_cycle"]["at"] == clock().isoformat()


@pytest.mark.asyncio
async def test_decision_log_lines_take_their_time_from_the_injected_clock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # DecisionLogger writes log files relative to the working directory
    clock = ControlledClock(datetime(2026, 3, 10, 4, 30, tzinfo=UTC))
    pod, _ = make_pod(tmp_path, clock)

    await pod.run_cycle()

    (log_file,) = (tmp_path / "logs" / "accounts" / "paper_test").glob("decisions-*.log")
    lines = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert lines and {line["timestamp"] for line in lines} == {clock().isoformat()}
    assert log_file.name == f"decisions-{clock().astimezone().strftime('%Y-%m-%d')}.log"  # the local date, as before


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [datetime(2020, 1, 15, 4, 30, tzinfo=UTC), datetime(2031, 6, 20, 4, 30, tzinfo=UTC)])
async def test_logged_decision_row_is_stamped_by_the_clock_and_counted_on_that_day_only(tmp_path, monkeypatch, start):
    monkeypatch.chdir(tmp_path)
    clock = ControlledClock(start)
    pod, session = make_pod(tmp_path, clock)

    await pod._decision_logger.log_decision(
        account_name="paper_test", symbol="LOGGED", signal="BUY", action=DecisionAction.EXECUTED,
        confidence=0.8, reasoning="r", market_state={},
    )

    (row,) = session.query(DecisionLog).all()
    stamped = row.timestamp if row.timestamp.tzinfo else row.timestamp.replace(tzinfo=UTC)
    assert stamped == start  # not the wall time the database would default to
    assert [d["symbol"] for d in pod._todays_decisions([]) if d["action"] == "executed"] == ["LOGGED"]

    clock.advance(timedelta(days=1))  # the next IST day
    assert [d for d in pod._todays_decisions([]) if d["action"] == "executed"] == []
