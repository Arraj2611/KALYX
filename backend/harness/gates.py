"""Gate runner: reports whether each gate passes, fails, or cannot be concluded from the data at hand.

Pure code: the only I/O is reading the gates YAML and the metrics JSON. It REPORTS and nothing else: it never
changes a stage, never trips the kill switch. ``cannot_conclude`` is never a pass. A gate cannot be concluded
when its metric is missing, when the metric is plumbing-only data but the gate needs forward data, when there
are fewer effective samples than the gate's ``min_n``, or when the value is not a finite number.

``python -m harness.gates --metrics metrics.json [--gates gates.yaml]`` prints one line per gate, the report
digest and the gates hash, and exits 0 whatever the verdicts are. It exits 2 when a file cannot be read or is
invalid.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Mapping, Sequence

import yaml

DEFAULT_GATES_PATH = Path(__file__).resolve().parent / "gates.yaml"

OPS = (">=", "<=", ">", "<")
GATE_DATA_CLASSES = ("forward", "any")
METRIC_DATA_CLASSES = ("forward", "plumbing_only")
_REQUIRED = ("id", "level", "metric", "op", "threshold", "data_class")
_ALLOWED = _REQUIRED + ("min_n",)


@dataclass(frozen=True)
class Gate:
    id: str
    level: str
    metric: str
    op: Literal[">=", "<=", ">", "<"]
    threshold: float
    data_class: Literal["forward", "any"]
    min_n: int = 0

    def __post_init__(self) -> None:
        name = self.id if isinstance(self.id, str) and self.id else repr(self.id)
        for field in ("id", "level", "metric"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value:
                raise ValueError(f"gate {name}: {field} must be a non-empty string")
        if self.op not in OPS:
            raise ValueError(f"gate {name}: unknown op {self.op!r}, expected one of {', '.join(OPS)}")
        if self.data_class not in GATE_DATA_CLASSES:
            raise ValueError(
                f"gate {name}: unknown data_class {self.data_class!r}, expected one of {', '.join(GATE_DATA_CLASSES)}"
            )
        if not _is_finite_number(self.threshold):
            raise ValueError(f"gate {name}: threshold must be a finite number, got {self.threshold!r}")
        if not _is_count(self.min_n):
            raise ValueError(f"gate {name}: min_n must be a non-negative integer, got {self.min_n!r}")


@dataclass(frozen=True)
class MetricValue:
    value: float
    data_class: Literal["forward", "plumbing_only"]
    n_effective: int


@dataclass(frozen=True)
class GateResult:
    gate_id: str
    status: Literal["pass", "fail", "cannot_conclude"]
    value: float | None
    reason: str


@dataclass(frozen=True)
class GateReport:
    results: tuple[GateResult, ...]
    gates_hash: str
    generated_at: str

    def digest(self) -> str:
        """sha256 of the canonical JSON (sorted keys, no spaces) of the whole report."""
        payload = {
            "gates_hash": self.gates_hash,
            "generated_at": self.generated_at,
            "results": [
                {"gate_id": r.gate_id, "status": r.status, "value": r.value, "reason": r.reason} for r in self.results
            ],
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    """A real number that is finite and fits a float (a huge int overflows float and is not usable)."""
    if not _is_number(value):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# ---- loading ----------------------------------------------------------------------------------------------


def _parse_gate(entry: object, index: int) -> Gate:
    if not isinstance(entry, dict):
        raise ValueError(f"gate #{index}: expected a mapping, got {type(entry).__name__}")
    label = entry.get("id")
    name = label if isinstance(label, str) and label else f"#{index}"
    missing = [f for f in _REQUIRED if f not in entry]
    if missing:
        raise ValueError(f"gate {name}: missing required field(s) {', '.join(missing)}")
    unknown = sorted(str(k) for k in entry if k not in _ALLOWED)
    if unknown:
        raise ValueError(f"gate {name}: unknown field(s) {', '.join(unknown)}")
    threshold = entry["threshold"]
    if _is_finite_number(threshold):
        threshold = float(threshold)  # may not overflow: _is_finite_number just proved it fits
    # Gate.__post_init__ is the one place that validates the fields and names the gate in the error.
    return Gate(
        id=entry["id"],
        level=entry["level"],
        metric=entry["metric"],
        op=entry["op"],
        threshold=threshold,
        data_class=entry["data_class"],
        min_n=entry.get("min_n", 0),
    )


def load_gates(path: Path) -> tuple[list[Gate], str]:
    """Return the gates in ``path`` and the sha256 of the file's bytes. Raises ValueError naming the gate."""
    raw = Path(path).read_bytes()
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: not valid YAML: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("gates"), list):
        raise ValueError(f"{path}: expected a mapping with a 'gates' list")
    if not document["gates"]:
        raise ValueError(f"{path}: no gates defined")
    gates: list[Gate] = []
    seen: set[str] = set()
    for index, entry in enumerate(document["gates"]):
        gate = _parse_gate(entry, index)
        if gate.id in seen:
            raise ValueError(f"gate {gate.id}: duplicate gate id")
        seen.add(gate.id)
        gates.append(gate)
    return gates, hashlib.sha256(raw).hexdigest()


def load_metrics(path: Path) -> dict[str, MetricValue]:
    """Read ``{metric: {value, data_class, n_effective}}``.

    A bool or non-numeric value, a bad n_effective or an unknown data_class is rejected with ValueError naming
    the metric. A float NaN or infinity is a number, so it loads; the gate then reports cannot_conclude.
    """
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"{path}: expected a JSON object of metrics")
    metrics: dict[str, MetricValue] = {}
    for name, entry in document.items():
        if not isinstance(entry, dict) or not {"value", "data_class", "n_effective"} <= set(entry):
            raise ValueError(f"metric {name}: expected an object with value, data_class and n_effective")
        if not _is_number(entry["value"]):
            raise ValueError(f"metric {name}: value must be a number, got {entry['value']!r}")
        try:
            value = float(entry["value"])
        except OverflowError:
            raise ValueError(f"metric {name}: value is too large for a float") from None
        if entry["data_class"] not in METRIC_DATA_CLASSES:
            raise ValueError(
                f"metric {name}: unknown data_class {entry['data_class']!r}, expected one of "
                f"{', '.join(METRIC_DATA_CLASSES)}"
            )
        if not _is_count(entry["n_effective"]):
            raise ValueError(f"metric {name}: n_effective must be a non-negative integer, got {entry['n_effective']!r}")
        metrics[name] = MetricValue(value, entry["data_class"], entry["n_effective"])
    return metrics


# ---- evaluation -------------------------------------------------------------------------------------------


def _compare(op: str, value: float, threshold: float) -> bool:
    if op == ">=":
        return value >= threshold
    if op == "<=":
        return value <= threshold
    if op == ">":
        return value > threshold
    if op == "<":
        return value < threshold
    raise ValueError(f"unknown op {op!r}")


def _cannot(gate: Gate, reason: str) -> GateResult:
    return GateResult(gate.id, "cannot_conclude", None, reason)


def _evaluate_one(gate: Gate, metrics: Mapping[str, MetricValue]) -> GateResult:
    metric = metrics.get(gate.metric)
    if metric is None:
        return _cannot(gate, f"metric {gate.metric} is missing")
    if metric.data_class not in METRIC_DATA_CLASSES:
        return _cannot(gate, f"metric {gate.metric} has unknown data_class {metric.data_class!r}")
    if gate.data_class == "forward" and metric.data_class != "forward":
        return _cannot(gate, f"gate needs forward data but metric {gate.metric} is {metric.data_class}")
    if not _is_count(metric.n_effective):
        return _cannot(gate, f"metric {gate.metric} has an invalid n_effective {metric.n_effective!r}")
    if metric.n_effective < gate.min_n:
        return _cannot(gate, f"n_effective {metric.n_effective} is below min_n {gate.min_n}")
    if not _is_number(metric.value) or not math.isfinite(metric.value):
        return _cannot(gate, f"metric {gate.metric} value is not a finite number")
    value = float(metric.value)
    ok = _compare(gate.op, value, gate.threshold)
    reason = f"{gate.metric} {value:g} {gate.op} {gate.threshold:g} is {'true' if ok else 'false'}"
    return GateResult(gate.id, "pass" if ok else "fail", value, reason)


def evaluate_gates(
    gates: Sequence[Gate], metrics: Mapping[str, MetricValue], now: datetime, gates_hash: str = ""
) -> GateReport:
    """Evaluate every gate against ``metrics``. ``now`` is stamped on the report; no clock is read here."""
    results = tuple(_evaluate_one(gate, metrics) for gate in gates)
    return GateReport(results=results, gates_hash=gates_hash, generated_at=now.isoformat())


# ---- CLI --------------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m harness.gates", description=__doc__.split("\n\n")[0])
    parser.add_argument("--metrics", required=True, type=Path, help="JSON object {metric: {value, data_class, n_effective}}")
    parser.add_argument("--gates", type=Path, default=DEFAULT_GATES_PATH, help="gates YAML (default: the shipped one)")
    parser.add_argument("--now", help="ISO timestamp for generated_at (default: the current UTC time)")
    args = parser.parse_args(argv)
    try:
        now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
        gates, gates_hash = load_gates(args.gates)
        metrics = load_metrics(args.metrics)
    except (OSError, ValueError, ArithmeticError, RecursionError) as exc:
        print(f"gates: {type(exc).__name__}: {exc}".splitlines()[0], file=sys.stderr)
        return 2
    report = evaluate_gates(gates, metrics, now, gates_hash=gates_hash)
    for r in report.results:
        value = "-" if r.value is None else f"{r.value:g}"
        print(f"{r.gate_id} {r.status} value={value} {r.reason}")
    print(f"digest: {report.digest()}")
    print(f"gates_hash: {report.gates_hash}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
