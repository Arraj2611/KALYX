"""Broker charges for one option round trip. Everything is written under ``tmp_path``."""

from pathlib import Path

import pytest

from app.signals.costs import Costs, load_costs, round_trip

BACKEND = Path(__file__).resolve().parents[2]

RATES = Costs(brokerage_per_order=20, stt_sell_pct=0.15, stamp_buy_pct=0.003,
              exchange_pct=0.03503, sebi_pct=0.0001, ipft_pct=0.0005, gst_pct=18)

NAMES = ("brokerage_per_order", "stt_sell_pct", "stamp_buy_pct", "exchange_pct", "sebi_pct", "ipft_pct", "gst_pct")


def test_round_trip_charges_for_one_lot():
    assert round_trip(RATES, 100.0, 130.0, 65) == pytest.approx(66.3554883)


def test_gst_is_not_charged_on_stt_or_stamp_duty():
    only_taxes = Costs(brokerage_per_order=0, stt_sell_pct=0.15, stamp_buy_pct=0.003,
                       exchange_pct=0, sebi_pct=0, ipft_pct=0, gst_pct=18)

    assert round_trip(only_taxes, 100.0, 130.0, 65) == pytest.approx(8450 * 0.0015 + 6500 * 0.00003)


def test_the_shipped_file_holds_the_spec_rates():
    assert load_costs(BACKEND / "config" / "signal_costs.yaml") == RATES


def test_an_absent_file_is_none(tmp_path):
    assert load_costs(tmp_path / "none.yaml") is None


def _write(path: Path, change: str) -> str:
    rates = dict(zip(NAMES, (20, 0.15, 0.003, 0.03503, 0.0001, 0.0005, 18)))
    if change == "missing":
        del rates["sebi_pct"]
    elif change == "unknown":
        rates["surprise_pct"] = 1
    elif change == "negative":
        rates["sebi_pct"] = -0.1
    elif change == "text":
        rates["sebi_pct"] = "a little"
    elif change == "not_finite":
        rates["sebi_pct"] = ".nan"
    elif change == "infinite":
        rates["sebi_pct"] = ".inf"
    path.write_text("".join(f"{name}: {value}\n" for name, value in rates.items()), encoding="utf-8")
    return "surprise_pct" if change == "unknown" else "sebi_pct"


@pytest.mark.parametrize("change", ["missing", "unknown", "negative", "text", "not_finite", "infinite"])
def test_a_bad_file_is_refused_naming_the_setting(tmp_path, change):
    named = _write(tmp_path / "costs.yaml", change)

    with pytest.raises(ValueError, match=named):
        load_costs(tmp_path / "costs.yaml")


def test_a_file_that_is_not_a_mapping_is_refused(tmp_path):
    (tmp_path / "costs.yaml").write_text("- 20\n- 0.15\n", encoding="utf-8")

    with pytest.raises(ValueError, match="costs"):
        load_costs(tmp_path / "costs.yaml")
