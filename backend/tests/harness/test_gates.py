"""Gate runner: pass, fail or cannot_conclude, and cannot_conclude is never a pass."""

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from harness.gates import (
    Gate,
    GateReport,
    MetricValue,
    evaluate_gates,
    load_gates,
    load_metrics,
    main,
)

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
SHIPPED = Path(__file__).resolve().parents[2] / "harness" / "gates.yaml"


def gate(op=">=", threshold=1.0, data_class="any", min_n=0, metric="m", gate_id="G-x"):
    return Gate(id=gate_id, level="t", metric=metric, op=op, threshold=threshold, data_class=data_class, min_n=min_n)


def mv(value, data_class="forward", n=100):
    return MetricValue(value=value, data_class=data_class, n_effective=n)


def status_of(g, metric_value):
    metrics = {} if metric_value is None else {g.metric: metric_value}
    return evaluate_gates([g], metrics, NOW).results[0].status


# ---- comparison operators -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "op,threshold,value,expected",
    [
        (">=", 5, 5, "pass"),
        (">=", 5, 4.999, "fail"),
        ("<=", 5, 5, "pass"),
        ("<=", 5, 5.001, "fail"),
        (">", 5, 5.001, "pass"),
        (">", 5, 5, "fail"),
        ("<", 5, 4.999, "pass"),
        ("<", 5, 5, "fail"),
    ],
)
def test_each_operator_passes_and_fails(op, threshold, value, expected):
    assert status_of(gate(op=op, threshold=threshold), mv(value)) == expected


def test_result_carries_gate_id_value_and_reason():
    result = evaluate_gates([gate(gate_id="G-a")], {"m": mv(3.0)}, NOW).results[0]
    assert result.gate_id == "G-a"
    assert result.value == 3.0
    assert result.reason


# ---- cannot_conclude paths ------------------------------------------------------------------------------


def test_missing_metric_is_cannot_conclude():
    result = evaluate_gates([gate()], {}, NOW).results[0]
    assert result.status == "cannot_conclude"
    assert result.value is None
    assert "m" in result.reason


def test_plumbing_only_metric_never_passes_a_forward_gate():
    g = gate(data_class="forward")
    # The value would pass, the data class forbids it.
    assert status_of(g, mv(99.0, data_class="plumbing_only")) == "cannot_conclude"
    # A plumbing_only value that would FAIL is not reported as a fail either: nothing can be concluded.
    assert status_of(g, mv(0.0, data_class="plumbing_only")) == "cannot_conclude"
    assert status_of(g, mv(99.0, data_class="forward")) == "pass"


def test_plumbing_only_metric_can_pass_an_any_gate():
    assert status_of(gate(data_class="any"), mv(99.0, data_class="plumbing_only")) == "pass"


def test_n_effective_below_min_n_is_cannot_conclude():
    g = gate(min_n=30)
    assert status_of(g, mv(99.0, n=29)) == "cannot_conclude"
    assert status_of(g, mv(99.0, n=30)) == "pass"
    assert status_of(g, mv(0.0, n=29)) == "cannot_conclude"  # not a fail either


def test_cannot_conclude_is_never_a_pass_on_any_path():
    g = gate(data_class="forward", min_n=10)
    for metric in (None, mv(99.0, "plumbing_only", 100), mv(99.0, "forward", 9), mv(float("nan"), "forward", 100)):
        assert status_of(g, metric) != "pass"


@pytest.mark.parametrize("op", [">=", "<=", ">", "<"])
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_metric_value_is_cannot_conclude(op, bad):
    # inf would satisfy ">=" and "<=" in the right direction; it must still not pass.
    result = evaluate_gates([gate(op=op)], {"m": mv(bad)}, NOW).results[0]
    assert result.status == "cannot_conclude"
    assert result.value is None
    assert "finite" in result.reason


def test_bool_or_non_numeric_value_is_cannot_conclude_in_evaluate():
    # evaluate_gates is defensive: a value that slipped past load_metrics is never a pass.
    for bad in (True, False, "5", None, [1]):
        assert status_of(gate(op=">=", threshold=0.0), mv(bad)) == "cannot_conclude"


def test_unknown_metric_data_class_is_cannot_conclude_in_evaluate():
    assert status_of(gate(data_class="any"), mv(5.0, data_class="live")) == "cannot_conclude"


def test_bad_n_effective_is_cannot_conclude_in_evaluate():
    for bad in (True, 3.5, "9", None):
        assert status_of(gate(), mv(5.0, n=bad)) == "cannot_conclude"


def test_empty_gates_list_gives_empty_report():
    report = evaluate_gates([], {"m": mv(1.0)}, NOW)
    assert report.results == ()
    assert report.digest()


def test_results_keep_gate_order():
    gates = [gate(gate_id="G-b"), gate(gate_id="G-a")]
    report = evaluate_gates(gates, {"m": mv(5.0)}, NOW)
    assert [r.gate_id for r in report.results] == ["G-b", "G-a"]


# ---- report -----------------------------------------------------------------------------------------------


def test_digest_is_stable_for_equal_input_and_changes_with_content():
    gates = [gate(gate_id="G-a"), gate(gate_id="G-b", op="<=", threshold=0.5)]
    metrics = {"m": mv(0.2)}
    one = evaluate_gates(gates, metrics, NOW, gates_hash="h")
    two = evaluate_gates(list(gates), dict(metrics), NOW, gates_hash="h")
    assert one.digest() == two.digest()
    assert len(one.digest()) == 64
    assert evaluate_gates(gates, {"m": mv(0.9)}, NOW, gates_hash="h").digest() != one.digest()
    assert evaluate_gates(gates, metrics, NOW, gates_hash="other").digest() != one.digest()
    assert evaluate_gates(gates, metrics, datetime(2026, 11, 6, tzinfo=timezone.utc), gates_hash="h").digest() != one.digest()


def test_digest_is_canonical_sorted_json():
    report = GateReport(results=(), gates_hash="h", generated_at="t")
    canonical = json.dumps(
        {"gates_hash": "h", "generated_at": "t", "results": []}, sort_keys=True, separators=(",", ":")
    )
    assert report.digest() == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_generated_at_comes_from_now_argument():
    assert evaluate_gates([], {}, NOW).generated_at == NOW.isoformat()


# ---- load_gates -------------------------------------------------------------------------------------------


GOOD = """gates:
  - id: G-a
    level: replay
    metric: m
    op: ">="
    threshold: 0.5
    data_class: any
    min_n: 10
  - id: G-b
    level: paper
    metric: n
    op: "<"
    threshold: 3
    data_class: forward
"""


def write(tmp_path, text, name="gates.yaml"):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def test_load_gates_returns_gates_and_sha256_of_file_bytes(tmp_path):
    path = write(tmp_path, GOOD)
    gates, digest = load_gates(path)
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert gates[0] == Gate("G-a", "replay", "m", ">=", 0.5, "any", 10)
    assert gates[1] == Gate("G-b", "paper", "n", "<", 3.0, "forward", 0)
    assert isinstance(gates[1].threshold, float)


def test_gates_hash_changes_when_the_yaml_bytes_change(tmp_path):
    first = load_gates(write(tmp_path, GOOD))[1]
    second = load_gates(write(tmp_path, GOOD + "# a comment\n", name="b.yaml"))[1]
    assert first != second


def test_empty_gates_list_loads(tmp_path):
    gates, digest = load_gates(write(tmp_path, "gates: []\n"))
    assert gates == []
    assert len(digest) == 64


@pytest.mark.parametrize("op", ["==", "!=", "=>", "gte", ""])
def test_load_gates_rejects_unknown_op_naming_the_gate(tmp_path, op):
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, GOOD.replace('op: ">="', f'op: "{op}"')))


@pytest.mark.parametrize("data_class", ["plumbing_only", "live", "FORWARD", ""])
def test_load_gates_rejects_unknown_data_class_naming_the_gate(tmp_path, data_class):
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, GOOD.replace("data_class: any", f'data_class: "{data_class}"')))


def test_load_gates_rejects_duplicate_ids(tmp_path):
    text = GOOD.replace("id: G-b", "id: G-a")
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, text))


@pytest.mark.parametrize("field", ["id", "level", "metric", "op", "threshold", "data_class"])
def test_load_gates_rejects_a_missing_required_field(tmp_path, field):
    entry = {"id": "G-a", "level": "t", "metric": "m", "op": ">=", "threshold": 1, "data_class": "any"}
    del entry[field]
    with pytest.raises(ValueError, match=field):
        load_gates(write(tmp_path, yaml.safe_dump({"gates": [entry]})))


def test_load_gates_names_the_gate_for_a_missing_field(tmp_path):
    text = GOOD.replace("    metric: n\n", "")
    with pytest.raises(ValueError, match="G-b.*metric|metric.*G-b"):
        load_gates(write(tmp_path, text))


def test_load_gates_rejects_unknown_fields(tmp_path):
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, GOOD.replace("min_n: 10", "min_n: 10\n    treshold: 3")))


@pytest.mark.parametrize("threshold", [".nan", ".inf", "true", '"high"'])
def test_load_gates_rejects_a_non_finite_or_non_numeric_threshold(tmp_path, threshold):
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, GOOD.replace("threshold: 0.5", f"threshold: {threshold}")))


@pytest.mark.parametrize("min_n", ["-1", "2.5", "true", '"ten"'])
def test_load_gates_rejects_a_bad_min_n(tmp_path, min_n):
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, GOOD.replace("min_n: 10", f"min_n: {min_n}")))


@pytest.mark.parametrize("text", ["", "[]", "gates: 3", "gates:\n  - just a string\n", "other: []"])
def test_load_gates_rejects_a_malformed_document(tmp_path, text):
    with pytest.raises(ValueError):
        load_gates(write(tmp_path, text))


def test_shipped_gates_yaml_loads_with_the_six_gates_and_thresholds():
    gates, digest = load_gates(SHIPPED)
    assert len(digest) == 64
    by_id = {g.id: g for g in gates}
    assert set(by_id) == {
        "G-safety-invariants",
        "G-agent-schema-valid",
        "G-data-freshness",
        "G-desk-false-alarms",
        "G-paper-net-lift-lower-bound",
        "G-live-paper-weeks",
    }
    expect = {
        "G-safety-invariants": ("drill_violations", "<=", 0.0, "any", 0),
        "G-agent-schema-valid": ("schema_valid_rate", ">=", 0.98, "any", 200),
        "G-data-freshness": ("days_inside_freshness_sla", ">=", 14.0, "forward", 0),
        "G-desk-false-alarms": ("false_alarm_rate", "<=", 0.40, "forward", 150),
        "G-paper-net-lift-lower-bound": ("net_lift_ci_lower", ">", 0.0, "forward", 30),
        "G-live-paper-weeks": ("paper_weeks_on_final_config", ">=", 8.0, "forward", 0),
    }
    for gate_id, (metric, op, threshold, data_class, min_n) in expect.items():
        g = by_id[gate_id]
        assert (g.metric, g.op, g.threshold, g.data_class, g.min_n) == (metric, op, threshold, data_class, min_n)


def test_shipped_gates_end_to_end_with_plumbing_only_metrics_cannot_conclude_forward_gates():
    gates, digest = load_gates(SHIPPED)
    metrics = {
        "drill_violations": mv(0.0, "plumbing_only", 1),
        "schema_valid_rate": mv(1.0, "plumbing_only", 500),
        "days_inside_freshness_sla": mv(30.0, "plumbing_only", 30),
        "false_alarm_rate": mv(0.0, "plumbing_only", 500),
        "net_lift_ci_lower": mv(5.0, "plumbing_only", 500),
        "paper_weeks_on_final_config": mv(52.0, "plumbing_only", 52),
    }
    status = {r.gate_id: r.status for r in evaluate_gates(gates, metrics, NOW, gates_hash=digest).results}
    assert status["G-safety-invariants"] == "pass"
    assert status["G-agent-schema-valid"] == "pass"
    for forward in ("G-data-freshness", "G-desk-false-alarms", "G-paper-net-lift-lower-bound", "G-live-paper-weeks"):
        assert status[forward] == "cannot_conclude"


# ---- load_metrics and the CLI ---------------------------------------------------------------------------


def write_metrics(tmp_path, payload, name="metrics.json"):
    path = tmp_path / name
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def test_load_metrics_parses_the_documented_shape(tmp_path):
    path = write_metrics(tmp_path, {"m": {"value": 0.5, "data_class": "forward", "n_effective": 12}})
    assert load_metrics(path) == {"m": MetricValue(0.5, "forward", 12)}


def test_load_metrics_rejects_an_unknown_data_class(tmp_path):
    path = write_metrics(tmp_path, {"m": {"value": 0.5, "data_class": "live", "n_effective": 12}})
    with pytest.raises(ValueError, match="m"):
        load_metrics(path)


@pytest.mark.parametrize("value", [True, False, "5", None, [1]])
def test_load_metrics_rejects_a_bool_or_non_numeric_value(tmp_path, value):
    path = write_metrics(tmp_path, {"m": {"value": value, "data_class": "forward", "n_effective": 12}})
    with pytest.raises(ValueError, match="m"):
        load_metrics(path)


@pytest.mark.parametrize("n", [True, 2.5, -1, "9", None])
def test_load_metrics_rejects_a_bad_n_effective(tmp_path, n):
    path = write_metrics(tmp_path, {"m": {"value": 1.0, "data_class": "forward", "n_effective": n}})
    with pytest.raises(ValueError, match="m"):
        load_metrics(path)


@pytest.mark.parametrize("payload", ["[]", '{"m": 3}', '{"m": {"value": 1}}', "not json"])
def test_load_metrics_rejects_a_malformed_document(tmp_path, payload):
    with pytest.raises(ValueError):
        load_metrics(write_metrics(tmp_path, payload))


def test_load_metrics_lets_nan_through_so_the_gate_can_say_cannot_conclude(tmp_path):
    path = write_metrics(tmp_path, '{"m": {"value": NaN, "data_class": "forward", "n_effective": 5}}')
    metrics = load_metrics(path)
    assert math.isnan(metrics["m"].value)
    assert status_of(gate(), metrics["m"]) == "cannot_conclude"


def test_cli_prints_one_line_per_gate_digest_and_hash_and_exits_zero_even_on_fail(tmp_path, capsys):
    gates_path = write(tmp_path, GOOD)
    metrics_path = write_metrics(
        tmp_path,
        {"m": {"value": 0.1, "data_class": "forward", "n_effective": 50}},  # G-a fails; G-b has no metric
    )
    code = main(["--metrics", str(metrics_path), "--gates", str(gates_path), "--now", NOW.isoformat()])
    out = capsys.readouterr().out.splitlines()
    assert code == 0
    assert any(line.startswith("G-a") and "fail" in line for line in out)
    assert any(line.startswith("G-b") and "cannot_conclude" in line for line in out)
    gates, gates_hash = load_gates(gates_path)
    expected = evaluate_gates(gates, load_metrics(metrics_path), NOW, gates_hash=gates_hash)
    assert f"digest: {expected.digest()}" in out
    assert f"gates_hash: {gates_hash}" in out


def test_cli_with_no_gates_prints_digest_and_exits_zero(tmp_path, capsys):
    code = main(["--metrics", str(write_metrics(tmp_path, {})), "--gates", str(write(tmp_path, "gates: []\n"))])
    out = capsys.readouterr().out
    assert code == 0
    assert "digest:" in out and "gates_hash:" in out


def test_cli_defaults_to_the_shipped_gates(tmp_path, capsys):
    code = main(["--metrics", str(write_metrics(tmp_path, {}))])
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("cannot_conclude") == 6


def test_cli_exits_two_when_a_file_cannot_be_read(tmp_path, capsys):
    assert main(["--metrics", str(tmp_path / "missing.json")]) == 2
    assert main(["--metrics", str(write_metrics(tmp_path, {})), "--gates", str(tmp_path / "missing.yaml")]) == 2
    assert capsys.readouterr().err


def test_cli_exits_two_on_an_invalid_metrics_or_gates_file(tmp_path, capsys):
    bad_metrics = write_metrics(tmp_path, {"m": {"value": True, "data_class": "forward", "n_effective": 1}})
    assert main(["--metrics", str(bad_metrics)]) == 2
    bad_gates = write(tmp_path, GOOD.replace('op: ">="', 'op: "~"'))
    assert main(["--metrics", str(write_metrics(tmp_path, {}, name="ok.json")), "--gates", str(bad_gates)]) == 2
    assert capsys.readouterr().err


# ---- review round 1: Gate validates itself; huge or deep input exits 2 --------------------------------------


@pytest.mark.parametrize("op", ["==", "!=", "=>", "gte", ""])
def test_gate_rejects_an_unknown_op_at_construction(op):
    with pytest.raises(ValueError, match="G-bad"):
        Gate(id="G-bad", level="t", metric="m", op=op, threshold=5.0, data_class="any")


@pytest.mark.parametrize("data_class", ["FORWARD", "plumbing_only", "live", ""])
def test_gate_rejects_an_unknown_data_class_at_construction(data_class):
    with pytest.raises(ValueError, match="G-bad"):
        Gate(id="G-bad", level="t", metric="m", op=">=", threshold=5.0, data_class=data_class)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": ""},
        {"metric": ""},
        {"threshold": float("nan")},
        {"threshold": float("inf")},
        {"threshold": True},
        {"threshold": "5"},
        {"threshold": 10**400},
        {"min_n": -1},
        {"min_n": 2.5},
        {"min_n": True},
    ],
)
def test_gate_rejects_other_bad_fields_at_construction(kwargs):
    fields = {"id": "G-bad", "level": "t", "metric": "m", "op": ">=", "threshold": 5.0, "data_class": "any", "min_n": 0}
    fields.update(kwargs)
    with pytest.raises(ValueError):
        Gate(**fields)


def test_hand_built_gate_with_a_valid_shape_still_evaluates():
    assert status_of(Gate("G-ok", "t", "m", "<", 5, "forward", 0), mv(1.0)) == "pass"


def test_metrics_value_too_large_for_a_float_is_a_value_error(tmp_path):
    path = write_metrics(tmp_path, '{"m": {"value": 1' + "0" * 400 + ', "data_class": "forward", "n_effective": 1}}')
    with pytest.raises(ValueError, match="m"):
        load_metrics(path)


def test_gate_threshold_too_large_for_a_float_is_a_value_error_naming_the_gate(tmp_path):
    with pytest.raises(ValueError, match="G-a"):
        load_gates(write(tmp_path, GOOD.replace("threshold: 0.5", "threshold: 1" + "0" * 400)))


def test_cli_exits_two_without_a_traceback_for_a_huge_metric_value(tmp_path, capsys):
    path = write_metrics(tmp_path, '{"m": {"value": 1' + "0" * 400 + ', "data_class": "forward", "n_effective": 1}}')
    assert main(["--metrics", str(path), "--gates", str(write(tmp_path, GOOD))]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1


def test_cli_exits_two_for_a_huge_gate_threshold(tmp_path, capsys):
    gates = write(tmp_path, GOOD.replace("threshold: 0.5", "threshold: 1" + "0" * 400))
    assert main(["--metrics", str(write_metrics(tmp_path, {})), "--gates", str(gates)]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1


def test_cli_exits_two_for_deeply_nested_json(tmp_path, capsys):
    path = write_metrics(tmp_path, "[" * 100000 + "]" * 100000)
    assert main(["--metrics", str(path), "--gates", str(write(tmp_path, GOOD))]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err and len(err.strip().splitlines()) == 1
