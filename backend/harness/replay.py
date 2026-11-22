"""Replay a window of recorded prices through a real AgentPod on a controlled clock.

The pod only ever sees prices the clock has reached (they come out of an in-memory event store through
``price_source_from_store``), and its model calls go through the router given, normally a cassette router.
The result is a ``RunRecord`` that holds only what the pod decided and did, with no database ids, broker order
ids or timestamps, so two replays of the same inputs have the same ``digest()``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.data.models  # noqa: F401  (registers the tables DecisionLog points at)
from app.agents.pod import AgentPod
from app.brokers.paper.adapter import PaperAdapter
from app.data.database import Base
from app.decisions.models import DecisionLog
from app.markets.calendar import MarketCalendar
from harness.cassette import MissingCassetteEntry
from harness.clock import ControlledClock
from harness.ledger import config_manifest
from harness.recording import PRICE_TICK, price_source_from_store
from harness.store import EventStore, make_session_factory

DataClass = Literal["forward", "plumbing_only"]


class ReplayDataError(ValueError):
    """The replay spec cannot produce an honest run (bad window, bad step, or no price to start from)."""


class ReplayRunError(RuntimeError):
    """The pod reported errors while replaying: the run is broken, so its record must not be trusted."""


@dataclass(frozen=True)
class PricePoint:
    time: datetime
    price: float


@dataclass(frozen=True)
class ReplaySpec:
    name: str
    account_name: str
    symbols: tuple[str, ...]
    start: datetime
    end: datetime
    step: timedelta
    prices: dict[str, tuple[PricePoint, ...]]
    pod_config: dict
    data_class: DataClass


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RunRecord:
    spec_name: str
    config_hash: str
    data_class: str
    decisions: tuple[dict, ...]
    final_positions: tuple[dict, ...]
    realised_pnl: float

    def digest(self) -> str:
        return _sha256(asdict(self))


def _validate(spec: ReplaySpec) -> None:
    debate = spec.pod_config.get("agents", {}).get("debate", {})
    if debate.get("enabled") and debate.get("anonymize") is not False:
        # app/agents/debate.py random.shuffle()s the arguments when anonymize is true (its default), so the judge
        # prompt differs run to run and a cassette replay would miss at random.
        raise ReplayDataError(
            f"{spec.name}: debate is enabled with anonymize not set to false; the judge prompt is shuffled at "
            "random, so the replay cannot be deterministic (set agents.debate.anonymize: false)"
        )
    if spec.start >= spec.end:
        raise ReplayDataError(f"{spec.name}: start {spec.start} is not before end {spec.end}")
    if spec.step <= timedelta(0):
        raise ReplayDataError(f"{spec.name}: step must be positive, got {spec.step}")
    for symbol in spec.symbols:
        if not any(point.time <= spec.start for point in spec.prices.get(symbol, ())):
            raise ReplayDataError(f"{spec.name}: {symbol} has no price point at or before {spec.start}")


def _price_store(spec: ReplaySpec) -> EventStore:
    store = EventStore(make_session_factory())
    for symbol in spec.symbols:
        for point in spec.prices.get(symbol, ()):
            moment = point.time.astimezone(timezone.utc)
            store.add(
                PRICE_TICK,
                f"{symbol}|{moment.isoformat()}",
                event_time=moment,
                available_time=moment,
                payload={"symbol": symbol, "price": float(point.price)},
                source="replay",
            )
    return store


class _FailureTripwire:
    """Passes calls to the router and remembers the first one that raised.

    The pod catches per-symbol errors and memory-update errors and carries on, which would let a replay with a
    changed prompt (or a broken model call) finish as if nothing was wrong. The runner re-raises instead:
    a missing cassette entry as itself, anything else as ``ReplayRunError``.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.failure: Exception | None = None

    def note(self, exc: Exception) -> None:
        self.failure = self.failure or exc

    def register_model(self, name: str, model: str) -> None:
        self._inner.register_model(name, model)

    async def generate(self, prompt: str, system_prompt: str = "", tier: str = "quick") -> str:
        try:
            return await self._inner.generate(prompt, system_prompt, tier)
        except Exception as exc:
            self.note(exc)
            raise

    async def generate_with_model(self, prompt: str, system_prompt: str, model_name: str) -> str:
        try:
            return await self._inner.generate_with_model(prompt, system_prompt, model_name)
        except Exception as exc:
            self.note(exc)
            raise

    async def aclose(self) -> None:
        await self._inner.aclose()

    def raise_if_missed(self) -> None:
        if isinstance(self.failure, MissingCassetteEntry):
            raise self.failure

    def raise_if_failed(self, moment: datetime) -> None:
        if self.failure is not None:
            raise ReplayRunError(f"step {moment.isoformat()}: {self.failure!r}") from self.failure


@contextmanager
def _scratch_cwd() -> Iterator[Path]:
    """DecisionLogger writes its log files relative to the working directory: point that at a throwaway dir."""
    previous = os.getcwd()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        os.chdir(scratch)
        try:
            yield Path(scratch)
        finally:
            os.chdir(previous)


def _pod_config(spec: ReplaySpec, prompts_dir: Path) -> dict:
    config = copy.deepcopy(spec.pod_config)
    agents = config.setdefault("agents", {})
    agents["watched_symbols"] = list(spec.symbols)
    agents["prompts_dir"] = str(prompts_dir)
    return config


def _decision_rows(session: Any) -> tuple[list[dict], float]:
    rows = session.query(DecisionLog).order_by(DecisionLog.id).all()
    decisions = [
        {
            "symbol": row.symbol,
            "signal": row.signal,
            "action": row.action,
            "skip_reason": row.skip_reason,
            "exit_reason": (row.market_state or {}).get("exit_reason"),
            "confidence": row.confidence,
        }
        for row in rows
    ]
    pnl = sum(
        row.outcome_actual
        for row in rows
        if row.action == "executed" and row.signal in ("BUY", "SELL") and row.outcome_actual is not None
    )
    return decisions, round(float(pnl), 6)


def _check_router_models(spec: ReplaySpec, router: Any, config: dict) -> None:
    """The ledger records the config's model ids; the answers come from the router's: they must be the same."""
    llm = config.get("agents", {}).get("llm", {})
    for attribute, key in (("quick_model", "quick_model"), ("deep_model", "deep_model")):
        if not hasattr(router, attribute):
            continue  # a router double without the attribute cannot be checked
        actual, configured = getattr(router, attribute), llm.get(key, "")
        if actual != configured:
            raise ReplayDataError(
                f"{spec.name}: the router's {attribute} is {actual!r} but the pod config's {key} is "
                f"{configured!r}; the ledger would record a model the run did not use"
            )


async def replay(spec: ReplaySpec, router: Any, *, prompts_dir: Path, ledger: Any = None) -> RunRecord:
    """Replay ``spec`` through a real pod and return what it decided.

    ``ledger`` is optional only until the first scorer exists: the H1 scorer must pass a ledger so every scored run
    counts as a trial (mandatory registration is deferred to H1 and the signature stays as it is).
    Debate must be off, or on with ``anonymize: false`` (the shuffle is random), and a router that exposes
    ``quick_model`` / ``deep_model`` must match the pod config's, or ``ReplayDataError`` is raised.
    """
    _validate(spec)
    prompts_dir = Path(prompts_dir).resolve()  # resolved before the working directory moves
    store = _price_store(spec)
    clock = ControlledClock(spec.start)
    config = _pod_config(spec, prompts_dir)
    _check_router_models(spec, router, config)
    paper = config.get("paper", {})

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    tripwire = _FailureTripwire(router)
    try:
        adapter = PaperAdapter(
            {"initial_capital": paper.get("initial_capital", 1_000_000), "slippage_pct": paper.get("slippage_pct", 0)},
            price_source=price_source_from_store(store, clock),
        )
        pod = AgentPod(
            account_name=spec.account_name,
            adapter=adapter,
            config=config,
            db=session,
            clock=clock,
            calendar=MarketCalendar(),
            llm_router=tripwire,
        )
        # The pod logs a failed memory update and carries on; the wrapper keeps the first one for the runner.
        store_outcome = pod.memory.store_outcome

        async def watched_store_outcome(**kwargs: Any) -> Any:
            try:
                return await store_outcome(**kwargs)
            except Exception as exc:
                tripwire.note(exc)
                raise

        pod.memory.store_outcome = watched_store_outcome
        with _scratch_cwd():
            moment = spec.start
            steps = closed_steps = 0
            while moment < spec.end:
                clock.set(moment)
                await pod._monitor_tick()
                result = await pod.run_cycle()
                steps += 1
                closed_steps += 1 if result.get("skipped_closed") else 0
                tripwire.raise_if_missed()
                if result.get("errors"):
                    raise ReplayRunError(
                        f"step {moment.isoformat()}: {result['errors']} errors of {result['evaluated']} "
                        f"symbols evaluated" + (f" ({tripwire.failure!r})" if tripwire.failure else "")
                    )
                tripwire.raise_if_failed(moment)
                moment += spec.step
            if closed_steps == steps:
                raise ReplayDataError(f"{spec.name}: the window {spec.start} to {spec.end} never overlaps market hours")
            decisions, realised = _decision_rows(session)
        positions = await adapter.get_positions()
    finally:
        session.close()
        engine.dispose()

    final_positions = tuple(
        {"symbol": p.symbol, "quantity": p.quantity, "average_price": p.average_price}
        for p in sorted(positions, key=lambda p: p.symbol)
        if p.quantity != 0
    )
    llm = config.get("agents", {}).get("llm", {})  # where the pod reads its model ids
    # The prompt directory's location is not part of the run: its content is hashed by the manifest's prompts part,
    # and a path in the hashed config would make the same run hash differently on another machine.
    hashed_config = copy.deepcopy(config)
    hashed_config["agents"].pop("prompts_dir", None)
    manifest = config_manifest(
        pod_config=hashed_config, prompts_dir=prompts_dir, model_ids=[llm.get("quick_model", ""), llm.get("deep_model", "")]
    )
    record = RunRecord(
        spec_name=spec.name,
        config_hash=manifest.hash,
        data_class=spec.data_class,
        decisions=tuple(decisions),
        final_positions=final_positions,
        realised_pnl=realised,
    )
    if ledger is not None:
        ledger.register(record, level="L3", label=spec.name)
    return record
