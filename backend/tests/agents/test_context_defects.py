"""What each agent is actually given: its prompt, its past lessons, a blind debate, and only new stream messages.

Prompt tests use the shipped config/accounts.yaml and the shipped prompt files. Earlier tests built their
own prompt folder, so nobody noticed that the shipped path matched no file.
"""

import copy
import json
import logging
import random
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from app.agents.pod import AgentPod
from app.agents.streams import AgentStreamPublisher, AgentStreamSubscriber
from app.decisions.models import DecisionAction
from tests.agents.test_core_cycle import signal, world  # noqa: F401  (world is a fixture)
from tests.agents.test_debate import context, judge, mock_llm_router, prompts_dir  # noqa: F401  (fixtures)

BACKEND = Path(__file__).resolve().parents[2]
ACCOUNTS = yaml.safe_load((BACKEND / "config" / "accounts.yaml").read_text(encoding="utf-8"))["accounts"]
AGENT_ACCOUNTS = [name for name, account in ACCOUNTS.items() if account.get("agents")]
LLM = {"quick_model": "m", "deep_model": "m"}
LLM_AGENTS = ("analyst", "bullish", "bearish", "judge", "memory", "strategist")  # pod attribute and prompt file name


def build_pod(config):
    return AgentPod(account_name="shipped", adapter=MagicMock(), config=config, db=MagicMock())


# --- 1. Prompts -------------------------------------------------------------


def assert_shipped_prompts(pod):
    for name in LLM_AGENTS:
        expected = (BACKEND / "prompts" / "defaults" / f"{name}.md").read_text(encoding="utf-8")
        assert getattr(pod, name).system_prompt == expected, name


def test_shipped_config_has_an_account_with_agents():
    assert AGENT_ACCOUNTS


@pytest.mark.parametrize("account", AGENT_ACCOUNTS)
def test_shipped_config_gives_every_llm_agent_its_prompt_file(account, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # must not depend on where the server was started
    assert_shipped_prompts(build_pod(copy.deepcopy(ACCOUNTS[account])))


def test_pod_without_prompts_dir_uses_the_shipped_prompts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert_shipped_prompts(build_pod({"agents": {"llm": LLM}}))


def test_missing_prompt_is_logged_as_an_error_for_llm_agents_only(tmp_path, caplog):
    with caplog.at_level(logging.ERROR, logger="app.agents.base"):
        build_pod({"agents": {"llm": LLM, "prompts_dir": str(tmp_path)}})

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert all(name in logged for name in LLM_AGENTS)
    assert "guardian" not in logged and "executor" not in logged  # plain code, they have no prompt


# --- 2. Lessons -------------------------------------------------------------


@pytest.mark.asyncio
async def test_lesson_from_a_closed_trade_reaches_the_next_analyst_prompt(world):  # noqa: F811
    await world.pod.run_cycle()
    world.ollama.responses["analyst"] = signal("HOLD", confidence=0.5, stoploss=None, target=None)
    world.market.prices["NIFTY"] = 89.0
    await world.pod.run_cycle()  # stop hit: the trade closes and the lesson is stored
    await world.pod.run_cycle()

    prompt = [body for agent, body in world.ollama.calls if agent == "analyst"][-1]["prompt"]
    learnings = prompt.split("## Past Learnings\n")[1].split("\n\n")[0]
    assert "Cut failed breakouts fast." in learnings
    assert "-33.0" in learnings  # the result stays next to the lesson


async def closed_trade(world, learning, symbol="NIFTY", account="paper_test"):  # noqa: F811
    log = world.pod._decision_logger
    common = dict(account_name=account, symbol=symbol, confidence=0.8)
    trade = await log.log_decision(signal="BUY", action=DecisionAction.EXECUTED, reasoning="r", market_state={}, **common)
    await log.fill_hindsight(trade, outcome_if_taken=-5.0, outcome_actual=-5.0)
    await log.log_decision(
        signal="REFLECTION", action=DecisionAction.SKIPPED, reasoning=learning, market_state={"reflection_for": trade}, **common
    )


@pytest.mark.asyncio
async def test_each_recalled_trade_carries_its_own_lesson(world):  # noqa: F811
    await closed_trade(world, "first")
    await closed_trade(world, "")  # the reflection could not be parsed
    await closed_trade(world, "third")
    await closed_trade(world, "other symbol", symbol="RELIANCE")
    await closed_trade(world, "other account", account="someone_else")

    recalled = await world.pod.memory.recall("NIFTY", strategy_id=None, market_state={})

    assert [item.get("learning") for item in recalled] == ["third", None, "first"]


@pytest.mark.asyncio
async def test_strategist_sees_the_lesson_and_the_result(world):  # noqa: F811
    await closed_trade(world, "Cut failed breakouts fast.")
    world.ollama.responses["strategist"] = "{}"

    await world.pod.strategist.suggest_improvement("s", {}, {})

    prompt = world.ollama.calls[-1][1]["prompt"]
    assert "Cut failed breakouts fast." in prompt and '"outcome_actual": -5.0' in prompt


# --- 3. Judge ---------------------------------------------------------------


async def judge_once(judge, context, router, stronger="A"):  # noqa: F811
    router.generate = AsyncMock(
        return_value=json.dumps({"proceed": True, "adjusted_confidence": 0.7, "reasoning": "r", "stronger_argument": stronger})
    )
    context.debate_result = {"bullish": {"argument": "BULL_TEXT"}, "bearish": {"argument": "BEAR_TEXT"}}
    output = await judge.run(context)
    return router.generate.call_args.kwargs["prompt"], output.data


@pytest.mark.asyncio
async def test_bull_is_labelled_a_about_half_the_time(judge, context, mock_llm_router):  # noqa: F811
    random.seed(7)
    prompts = [(await judge_once(judge, context, mock_llm_router))[0] for _ in range(200)]

    assert 70 <= sum("Argument A:\nBULL_TEXT" in prompt for prompt in prompts) <= 130
    assert all(prompt.index("Argument A") < prompt.index("Argument B") for prompt in prompts)


@pytest.mark.asyncio
async def test_verdict_names_the_side_behind_the_label(judge, context, mock_llm_router):  # noqa: F811
    random.seed(7)
    seen = set()
    for _ in range(40):
        for label in ("A", "B"):
            prompt, data = await judge_once(judge, context, mock_llm_router, stronger=label)
            expected = "bullish" if f"Argument {label}:\nBULL_TEXT" in prompt else "bearish"
            assert data["stronger_side"] == expected
            seen.add((label, expected))
    assert len(seen) == 4


@pytest.mark.asyncio
async def test_verdict_with_an_unknown_label_names_no_side(judge, context, mock_llm_router):  # noqa: F811
    _, data = await judge_once(judge, context, mock_llm_router, stronger=["A"])
    assert data["stronger_side"] is None


@pytest.mark.asyncio
async def test_anonymize_off_keeps_the_fixed_order(judge, context, mock_llm_router):  # noqa: F811
    context.config = {"debate": {"anonymize": False}}
    for _ in range(20):
        prompt, _ = await judge_once(judge, context, mock_llm_router)
        assert "Argument A:\nBULL_TEXT" in prompt


@pytest.mark.asyncio
async def test_judge_sees_the_market_state(judge, context, mock_llm_router):  # noqa: F811
    prompt, _ = await judge_once(judge, context, mock_llm_router)
    assert '"ltp": 22500' in prompt


@pytest.mark.asyncio
async def test_failed_argument_does_not_name_its_side(judge, context, mock_llm_router):  # noqa: F811
    from app.agents.debate import DebateAgent

    for side in ("bullish", "bearish"):
        agent = DebateAgent(side, mock_llm_router, judge.prompts_dir, "zerodha_main")
        assert side not in agent._parse("not json")["argument"]


# --- 4. Streams -------------------------------------------------------------


class FakeStreams:
    """The part of Redis Streams used here: XADD, and XREAD returning entries after the given id."""

    def __init__(self):
        self.entries = {}

    async def xadd(self, name, fields):
        entries = self.entries.setdefault(name, [])
        entries.append((f"{len(entries) + 1}-0", fields))
        return entries[-1][0]

    async def xread(self, streams, block=None, count=None):
        def number(entry_id):
            return int(str(entry_id).split("-")[0])

        found = [(n, [e for e in self.entries.get(n, []) if number(e[0]) > number(last)][:count]) for n, last in streams.items()]
        return [(name, entries) for name, entries in found if entries]


@pytest.fixture
def streams():
    redis = FakeStreams()
    return redis, AgentStreamPublisher(redis), AgentStreamSubscriber(redis)


@pytest.mark.asyncio
async def test_each_message_is_delivered_once_and_in_order(streams):
    _, publisher, subscriber = streams
    got = []

    async def handler(message):
        got.append(message["n"])

    await subscriber.subscribe("stream:signals:a", handler)
    for n in range(12):
        await publisher.publish_signal("a", {"n": n})

    assert [m["n"] for m in await subscriber.poll()] == list(range(10))
    assert [m["n"] for m in await subscriber.poll()] == [10, 11]
    assert await subscriber.poll() == []
    assert got == list(range(12))


@pytest.mark.asyncio
async def test_streams_keep_separate_positions(streams):
    _, publisher, subscriber = streams
    for account in ("a", "b"):
        await subscriber.subscribe(f"stream:signals:{account}", AsyncMock())
    await publisher.publish_signal("a", {"n": "a1"})
    await publisher.publish_signal("a", {"n": "a2"})
    await subscriber.poll()
    await publisher.publish_signal("b", {"n": "b1"})

    assert [m["n"] for m in await subscriber.poll()] == ["b1"]


@pytest.mark.asyncio
async def test_failing_callback_does_not_block_or_repeat_messages(streams, caplog):
    _, publisher, subscriber = streams
    callback = AsyncMock(side_effect=[RuntimeError("boom"), None])
    await subscriber.subscribe("stream:signals:a", callback)
    await publisher.publish_signal("a", {"n": 1})
    await publisher.publish_signal("a", {"n": 2})

    assert [m["n"] for m in await subscriber.poll()] == [1, 2]
    assert await subscriber.poll() == []
    assert callback.await_count == 2
    assert "1-0" in caplog.text  # the failed message can be found again
