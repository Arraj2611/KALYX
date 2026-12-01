"""Canned inputs for the replay runner."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from harness.replay import PricePoint, ReplaySpec

AGENT_NAMES = ("analyst", "bullish", "bearish", "judge", "memory", "strategist")


def write_stub_prompts(directory: Path, text: str = "You are the {name} agent.") -> Path:
    """One prompt file per agent under ``directory/defaults``; ``{name}`` in ``text`` becomes the agent name."""
    defaults = Path(directory) / "defaults"
    defaults.mkdir(parents=True, exist_ok=True)
    for name in AGENT_NAMES:
        (defaults / f"{name}.md").write_text(text.replace("{name}", name), encoding="utf-8")
    return Path(directory)


def _plumbing_pod_config() -> dict:
    return {
        "broker": "paper",
        "mode": "paper",
        "market": "NSE",
        "paper": {"initial_capital": 1_000_000, "slippage_pct": 0},
        "agents": {
            "enabled": True,
            "eval_interval_seconds": 900,
            "debate": {"enabled": False},
            "guardian": {
                "max_loss_day": 50_000,
                "max_capital_pct": 80,
                "max_trades_day": 50,
                "min_confidence": 0.6,
                "max_position_concentration_pct": 30,
            },
            "llm": {"quick_model": "m", "deep_model": "m", "max_retries": 1},
            "monitor_interval_seconds": 0.05,
            "market_gate": True,
            "memory": {"recall_limit": 10},
        },
    }


def plumbing_day() -> ReplaySpec:
    """Wednesday 2026-11-04, 09:30 to 10:45 IST in 15-minute steps, NIFTY only, NSE gate on.

    The price holds at 100 for the first two steps (room for an entry), then drops through a stop at 90.
    It tests the wiring end to end; the prices are invented, so the run says nothing about any strategy.
    """
    start = datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc)  # 09:30 IST
    step = timedelta(minutes=15)
    path = (100.0, 100.0, 89.0, 89.0, 89.0)
    return ReplaySpec(
        name="plumbing_day",
        account_name="replay_plumbing",
        symbols=("NIFTY",),
        start=start,
        end=start + step * len(path),
        step=step,
        prices={"NIFTY": tuple(PricePoint(start + step * i, price) for i, price in enumerate(path))},
        pod_config=_plumbing_pod_config(),
        data_class="plumbing_only",
    )
