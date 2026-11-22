import asyncio
import hashlib
import json

import pytest

from harness.cassette import Cassette, CassetteRouter, MissingCassetteEntry, cassette_key


def run(coro):
    return asyncio.run(coro)


class ScriptedRouter:
    """Returns canned text and counts calls; stands in for LLMRouter."""

    def __init__(self, reply="canned"):
        self.reply = reply
        self.calls = []
        self.named = {}
        self.closed = 0

    def register_model(self, name, model):
        self.named[name] = model

    async def generate(self, prompt, system_prompt="", tier="quick"):
        self.calls.append(("generate", prompt, system_prompt, tier))
        return f"{self.reply}:{prompt}"

    async def generate_with_model(self, prompt, system_prompt, model_name):
        if model_name not in self.named:
            raise KeyError(model_name)
        self.calls.append(("generate_with_model", prompt, system_prompt, model_name))
        return f"{self.reply}:{model_name}:{prompt}"

    async def aclose(self):
        self.closed += 1


def router(path, mode, inner=None):
    return CassetteRouter(Cassette(path), mode, quick_model="q-model", deep_model="d-model", inner=inner)


def test_live_then_cassette_returns_the_same_answers_without_calling_the_inner_router(tmp_path):
    path = tmp_path / "c.jsonl"
    inner = ScriptedRouter()
    live = router(path, "live", inner)
    first = run(live.generate("p1", "sys", "quick"))
    second = run(live.generate("p2", "sys", "deep"))
    assert len(inner.calls) == 2

    replay_inner = ScriptedRouter(reply="WRONG")
    replay = router(path, "cassette", replay_inner)
    assert run(replay.generate("p1", "sys", "quick")) == first
    assert run(replay.generate("p2", "sys", "deep")) == second
    assert replay_inner.calls == []

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    meta = lines[0]["meta"]
    assert meta["model"] == "q-model" and meta["tier"] == "quick" and meta["latency_ms"] >= 0
    assert lines[1]["meta"]["model"] == "d-model"


def test_cassette_mode_raises_missing_entry_naming_model_and_hashes(tmp_path):
    path = tmp_path / "c.jsonl"
    run(router(path, "live", ScriptedRouter()).generate("original prompt", "sys", "quick"))

    replay = router(path, "cassette")
    with pytest.raises(MissingCassetteEntry) as excinfo:
        run(replay.generate("changed prompt", "sys", "quick"))
    message = str(excinfo.value)
    assert "q-model" in message and "quick" in message
    assert hashlib.sha256(b"sys").hexdigest()[:12] in message
    assert hashlib.sha256(b"changed prompt").hexdigest()[:12] in message
    assert isinstance(excinfo.value, KeyError)


def test_mixed_mode_uses_the_cassette_when_present_and_records_new_calls(tmp_path):
    path = tmp_path / "c.jsonl"
    run(router(path, "live", ScriptedRouter(reply="old")).generate("known", "s"))

    inner = ScriptedRouter(reply="new")
    mixed = router(path, "mixed", inner)
    assert run(mixed.generate("known", "s")) == "old:known"
    assert inner.calls == []
    assert run(mixed.generate("fresh", "s")) == "new:fresh"
    assert len(inner.calls) == 1

    # the new call was recorded: a cassette-only router now answers it
    assert run(router(path, "cassette").generate("fresh", "s")) == "new:fresh"


def test_key_changes_with_any_of_model_tier_system_prompt_prompt():
    base = dict(model="m", tier="quick", system_prompt="s", prompt="p")
    keys = {cassette_key(**base)}
    for field, value in (("model", "m2"), ("tier", "deep"), ("system_prompt", "s2"), ("prompt", "p2")):
        keys.add(cassette_key(**{**base, field: value}))
    assert len(keys) == 5
    assert cassette_key(**base) == cassette_key(**base)
    assert len(cassette_key(**base)) == 64


def test_truncated_last_line_is_skipped_on_load(tmp_path):
    path = tmp_path / "c.jsonl"
    key = cassette_key(model="m", tier="quick", system_prompt="s", prompt="p")
    good = json.dumps({"key": key, "response": "hello", "meta": {"model": "m"}})
    path.write_text(good + "\n" + good[: len(good) // 2], encoding="utf-8")

    cassette = Cassette(path)
    assert cassette.get(key) == {"response": "hello", "meta": {"model": "m"}}
    assert cassette.get("other") is None


def test_missing_file_is_an_empty_cassette_and_put_creates_it(tmp_path):
    path = tmp_path / "sub" / "c.jsonl"
    cassette = Cassette(path)
    assert cassette.get("k") is None
    cassette.put("k", "résumé", {"model": "m"})
    assert Cassette(path).get("k") == {"response": "résumé", "meta": {"model": "m"}}


def test_named_models_resolve_through_register_model(tmp_path):
    path = tmp_path / "c.jsonl"
    inner = ScriptedRouter()
    live = router(path, "live", inner)
    with pytest.raises(KeyError):
        run(live.generate_with_model("p", "s", "bullish"))
    live.register_model("bullish", "bull-model")
    out = run(live.generate_with_model("p", "s", "bullish"))
    assert out == "canned:bullish:p"
    assert inner.named == {"bullish": "bull-model"}

    replay = router(path, "cassette")
    with pytest.raises(KeyError):
        run(replay.generate_with_model("p", "s", "bearish"))
    replay.register_model("bullish", "bull-model")
    assert run(replay.generate_with_model("p", "s", "bullish")) == out
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert line["meta"]["model"] == "bull-model"


def test_live_modes_need_an_inner_router_and_aclose_forwards(tmp_path):
    with pytest.raises(ValueError):
        router(tmp_path / "c.jsonl", "live")
    inner = ScriptedRouter()
    run(router(tmp_path / "c.jsonl", "mixed", inner).aclose())
    assert inner.closed == 1
    run(router(tmp_path / "c.jsonl", "cassette").aclose())


def test_pod_accepts_an_injected_router(tmp_path, monkeypatch):
    from tests.agents.test_core_cycle import FakeMarket, make_pod, signal
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace

    import app.data.models  # noqa: F401
    from app.brokers.paper.adapter import PaperAdapter
    from app.data.database import Base

    monkeypatch.chdir(tmp_path)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    market = FakeMarket({"NIFTY": 100.0})
    adapter = PaperAdapter({"initial_capital": 1_000_000, "slippage_pct": 0}, price_source=market)
    alerts = MagicMock()
    alerts.send_warning = AsyncMock()
    # the url is unreachable: any call that bypassed the injected router would fail
    dead = SimpleNamespace(url="http://127.0.0.1:9")
    class AnalystRouter(ScriptedRouter):
        async def generate(self, prompt, system_prompt="", tier="quick"):
            self.calls.append(("generate", prompt, system_prompt, tier))
            return signal()

    scripted = AnalystRouter()
    pod = make_pod(tmp_path, dead, adapter, session, alerts, llm_router=scripted)
    assert pod.llm_router is scripted

    result = run(pod.run_cycle())

    assert result["errors"] == 0
    assert [c for c in scripted.calls if "analyst" in c[2]]
    session.close()


def test_a_put_after_a_truncated_line_is_not_swallowed(tmp_path):
    path = tmp_path / "c.jsonl"
    path.write_text('{"key": "a", "resp', encoding="utf-8")
    cassette = Cassette(path)
    cassette.put("k", "v", {})
    assert Cassette(path).get("k") == {"response": "v", "meta": {}}


def test_responses_with_unicode_line_separators_survive_a_reload(tmp_path):
    # json.dumps(ensure_ascii=False) writes U+2028, U+2029 and U+0085 raw; str.splitlines() splits on them.
    path = tmp_path / "c.jsonl"
    tricky = "before mid after\x85end"
    cassette = Cassette(path)
    cassette.put("tricky", tricky, {"model": "m"})
    cassette.put("plain", "normal", {"model": "m"})

    reloaded = Cassette(path)
    assert reloaded.get("tricky") == {"response": tricky, "meta": {"model": "m"}}
    assert reloaded.get("plain") == {"response": "normal", "meta": {"model": "m"}}


def test_pod_with_debate_registers_the_named_models_on_the_injected_router(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import app.data.models  # noqa: F401
    from app.brokers.paper.adapter import PaperAdapter
    from app.data.database import Base
    from tests.agents.test_core_cycle import FakeMarket, make_pod

    monkeypatch.chdir(tmp_path)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    adapter = PaperAdapter({"initial_capital": 1_000_000, "slippage_pct": 0}, price_source=FakeMarket({"NIFTY": 100.0}))
    alerts = MagicMock()
    alerts.send_warning = AsyncMock()
    scripted = ScriptedRouter()

    make_pod(
        tmp_path, SimpleNamespace(url="http://127.0.0.1:9"), adapter, session, alerts,
        agents={"debate": {"enabled": True}}, llm_router=scripted,
    )

    assert set(scripted.named) == {"bullish", "bearish", "judge"}
    session.close()
