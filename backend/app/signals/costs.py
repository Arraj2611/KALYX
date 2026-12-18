"""What a broker takes for one option round trip: one buy order and one sell order, both intraday.

The rates live in ``config/signal_costs.yaml``, apart from ``signals.yaml``, so that a change of charges does not
change the settings version and restart the count of evidence.
"""

import math
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Optional

import yaml


@dataclass(frozen=True)
class Costs:
    brokerage_per_order: float  # rupees, each order
    stt_sell_pct: float  # percent of the premium sold
    stamp_buy_pct: float  # percent of the premium bought
    exchange_pct: float  # percent of premium, both orders
    sebi_pct: float  # percent of premium, both orders
    ipft_pct: float  # percent of premium, both orders (investor protection fund)
    gst_pct: float  # percent, on brokerage + exchange + SEBI + protection fund only


def load_costs(path: Path) -> Optional[Costs]:
    """The rates in ``path``; ``None`` when the file is absent; ``ValueError`` naming the setting otherwise."""
    if not path.exists():
        return None
    found = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(found, dict):
        raise ValueError(f"costs file {path.name} must be a mapping of setting names to numbers")
    wanted = [field.name for field in fields(Costs)]
    for name in found:
        if name not in wanted:
            raise ValueError(f"unknown costs setting {name}")
    values = {}
    for name in wanted:
        if name not in found:
            raise ValueError(f"costs setting {name} is missing")
        value = found[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"costs setting {name} must be a number, not {value!r}")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"costs setting {name} must be a number that is not negative")
        values[name] = float(value)
    return Costs(**values)


def round_trip(costs: Costs, buy: float, sell: float, quantity: int) -> float:
    """Rupees for buying ``quantity`` units at ``buy`` and selling them at ``sell``, unrounded."""
    bought, sold = buy * quantity, sell * quantity
    traded = bought + sold
    brokerage = 2 * costs.brokerage_per_order
    exchange = traded * costs.exchange_pct / 100
    sebi = traded * costs.sebi_pct / 100
    protection = traded * costs.ipft_pct / 100
    gst = (brokerage + exchange + sebi + protection) * costs.gst_pct / 100
    stt = sold * costs.stt_sell_pct / 100
    stamp = bought * costs.stamp_buy_pct / 100
    return brokerage + exchange + sebi + protection + gst + stt + stamp
