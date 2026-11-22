"""Config manifest and trial ledger: what a run was made of, and a row for every scored run."""

import pytest

from harness.cassette import Cassette, CassetteRouter
from harness.fixtures import plumbing_day, write_stub_prompts
from harness.ledger import Manifest, TrialLedger, config_manifest, paper_clock_reset_needed
from harness.replay import RunRecord, replay
from harness.store import make_session_factory

from tests.harness.test_replay import ScriptedAnalyst


def manifest(tmp_path, **overrides):
    prompts = overrides.pop("prompts_dir", None) or write_stub_prompts(tmp_path / "prompts")
    kwargs = {"pod_config": {"a": 1, "b": {"c": 2}}, "prompts_dir": prompts, "model_ids": ["m1", "m2"]}
    kwargs.update(overrides)
    return config_manifest(**kwargs)


def record(name="run", pnl=1.0):
    return RunRecord(name, "cfg", "plumbing_only", ({"symbol": "X"},), (), pnl)


def test_same_inputs_give_the_same_manifest(tmp_path):
    first, second = manifest(tmp_path), manifest(tmp_path)
    assert isinstance(first, Manifest)
    assert first == second and first.hash == second.hash
    assert set(first.parts) == {"config", "prompts", "models"}


def test_config_key_order_does_not_change_the_hash(tmp_path):
    assert manifest(tmp_path).hash == manifest(tmp_path, pod_config={"b": {"c": 2}, "a": 1}).hash


def test_editing_a_prompt_changes_the_prompts_part_and_the_hash(tmp_path):
    prompts = write_stub_prompts(tmp_path / "prompts")
    before = manifest(tmp_path, prompts_dir=prompts)
    target = sorted(prompts.rglob("*.md"))[0]
    target.write_text(target.read_text(encoding="utf-8") + "\nOne more rule.", encoding="utf-8")
    after = manifest(tmp_path, prompts_dir=prompts)

    assert after.parts["prompts"] != before.parts["prompts"]
    assert after.parts["config"] == before.parts["config"] and after.parts["models"] == before.parts["models"]
    assert after.hash != before.hash


def test_renaming_a_prompt_file_changes_the_prompts_part(tmp_path):
    prompts = write_stub_prompts(tmp_path / "prompts")
    before = manifest(tmp_path, prompts_dir=prompts)
    target = sorted(prompts.rglob("*.md"))[0]
    target.rename(target.with_name("renamed_" + target.name))
    assert manifest(tmp_path, prompts_dir=prompts).parts["prompts"] != before.parts["prompts"]


def test_adding_a_model_id_changes_the_models_part(tmp_path):
    before = manifest(tmp_path)
    after = manifest(tmp_path, model_ids=["m1", "m2", "m3"])
    assert after.parts["models"] != before.parts["models"] and after.hash != before.hash


def test_model_id_order_does_not_matter(tmp_path):
    assert manifest(tmp_path, model_ids=["m2", "m1"]).hash == manifest(tmp_path).hash


def test_changing_the_config_changes_the_config_part(tmp_path):
    before = manifest(tmp_path)
    after = manifest(tmp_path, pod_config={"a": 2})
    assert after.parts["config"] != before.parts["config"] and after.hash != before.hash


def test_paper_clock_resets_on_a_change_unless_a_golden_replay_shows_no_decision_changed(tmp_path):
    old, new = manifest(tmp_path), manifest(tmp_path, model_ids=["other"])
    assert paper_clock_reset_needed(old, new) is True
    assert paper_clock_reset_needed(old, new, decisions_unchanged=True) is False
    assert paper_clock_reset_needed(old, old) is False


def test_register_returns_increasing_ids_and_count_filters_by_level():
    ledger = TrialLedger(make_session_factory())
    first = ledger.register(record("a"), level="L3", label="a")
    second = ledger.register(record("b"), level="L3", label="b")
    third = ledger.register(record("c"), level="L4", label="c", metrics={"sharpe": 1.5})

    assert first < second < third
    assert ledger.count() == 3 and ledger.count("L3") == 2 and ledger.count("L4") == 1 and ledger.count("L9") == 0


def test_rows_carry_the_run_identity_and_metrics():
    ledger = TrialLedger(make_session_factory())
    rec = record("a")
    row_id = ledger.register(rec, level="L4", label="lbl", metrics={"sharpe": 1.5})

    (row,) = ledger.rows()
    assert row["id"] == row_id
    assert row["level"] == "L4" and row["label"] == "lbl" and row["spec_name"] == "a"
    assert row["config_hash"] == "cfg" and row["data_class"] == "plumbing_only"
    assert row["run_digest"] == rec.digest()
    assert row["metrics"] == {"sharpe": 1.5}
    assert row["registered_at"] is not None


def test_rows_are_never_rewritten_by_a_second_register_of_the_same_record():
    ledger = TrialLedger(make_session_factory())
    rec = record("a")
    ledger.register(rec, level="L3")
    ledger.register(rec, level="L3")
    assert ledger.count() == 2 and ledger.rows()[0]["metrics"] == {}


@pytest.mark.asyncio
async def test_replay_registers_exactly_one_row_per_call_with_the_record_digest(tmp_path):
    prompts = write_stub_prompts(tmp_path / "prompts")
    path = tmp_path / "day.cassette.jsonl"
    router = lambda mode, inner=None: CassetteRouter(Cassette(path), mode, quick_model="m", deep_model="m", inner=inner)
    ledger = TrialLedger(make_session_factory())

    first = await replay(plumbing_day(), router("live", ScriptedAnalyst()), prompts_dir=prompts, ledger=ledger)
    assert ledger.count() == 1
    second = await replay(plumbing_day(), router("cassette"), prompts_dir=prompts, ledger=ledger)

    assert ledger.count() == 2 and ledger.count("L3") == 2
    rows = ledger.rows()
    assert [r["run_digest"] for r in rows] == [first.digest(), second.digest()]
    assert rows[0]["spec_name"] == plumbing_day().name and rows[0]["config_hash"] == first.config_hash


@pytest.mark.asyncio
async def test_replay_config_hash_is_the_manifest_hash_of_the_config_actually_used(tmp_path):
    import harness.replay as replay_module

    prompts = write_stub_prompts(tmp_path / "prompts")
    path = tmp_path / "day.cassette.jsonl"
    spec = plumbing_day()
    record_ = await replay(spec, CassetteRouter(Cassette(path), "live", quick_model="m", deep_model="m", inner=ScriptedAnalyst()), prompts_dir=prompts)

    used = replay_module._pod_config(spec, prompts.resolve())
    hashed = {**used, "agents": {k: v for k, v in used["agents"].items() if k != "prompts_dir"}}
    expected = config_manifest(
        pod_config=hashed, prompts_dir=prompts, model_ids=[used["agents"]["llm"]["quick_model"], used["agents"]["llm"]["deep_model"]]
    )
    assert record_.config_hash == expected.hash
    assert used["agents"]["watched_symbols"] == list(spec.symbols)


@pytest.mark.asyncio
async def test_editing_a_prompt_in_place_changes_the_replay_config_hash_and_digest(tmp_path):
    prompts = write_stub_prompts(tmp_path / "prompts")
    live = lambda name: CassetteRouter(
        Cassette(tmp_path / name), "live", quick_model="m", deep_model="m", inner=ScriptedAnalyst()
    )
    before = await replay(plumbing_day(), live("a.jsonl"), prompts_dir=prompts)

    target = sorted(prompts.rglob("*.md"))[0]
    target.write_text(target.read_text(encoding="utf-8") + "\nx", encoding="utf-8")
    after = await replay(plumbing_day(), live("b.jsonl"), prompts_dir=prompts)

    assert after.config_hash != before.config_hash and after.digest() != before.digest()


@pytest.mark.asyncio
async def test_identical_prompts_in_different_directories_give_the_same_hash_and_digest(tmp_path):
    first_dir = write_stub_prompts(tmp_path / "one" / "prompts")
    second_dir = write_stub_prompts(tmp_path / "two" / "elsewhere" / "prompts")
    path = tmp_path / "day.cassette.jsonl"
    live = CassetteRouter(Cassette(path), "live", quick_model="m", deep_model="m", inner=ScriptedAnalyst())
    first = await replay(plumbing_day(), live, prompts_dir=first_dir)

    replayed = CassetteRouter(Cassette(path), "cassette", quick_model="m", deep_model="m")
    second = await replay(plumbing_day(), replayed, prompts_dir=second_dir)

    assert second.config_hash == first.config_hash
    assert second.digest() == first.digest()


def test_line_endings_do_not_change_the_prompts_part(tmp_path):
    # A Windows checkout (CRLF) and a Linux deploy (LF) must give the same manifest.
    text = "You are the analyst.\nBe careful.\n\nNever size up after a loss.\n"
    lf, crlf = tmp_path / "lf", tmp_path / "crlf"
    lf.mkdir(), crlf.mkdir()
    (lf / "analyst.md").write_bytes(text.encode("utf-8"))
    (crlf / "analyst.md").write_bytes(text.replace("\n", "\r\n").encode("utf-8"))

    assert manifest(tmp_path, prompts_dir=lf).parts["prompts"] == manifest(tmp_path, prompts_dir=crlf).parts["prompts"]
