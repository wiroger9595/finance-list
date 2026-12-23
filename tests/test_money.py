from decimal import Decimal

import pytest

from app.money import MoneyError, format_usd, from_micros, quantize_micros, to_micros


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("100.00", 100_000_000),
        ("1,234.56", 1_234_560_000),
        ("50.5", 50_500_000),
        ("0.000001", 1),
        ("-20", -20_000_000),
        ("(1,234.56)", -1_234_560_000),  # 會計格式的負數
        ("$ 99.99", 99_990_000),
        ("USD 10", 10_000_000),
        (Decimal("10.25"), 10_250_000),
        (7, 7_000_000),
    ],
)
def test_to_micros_accepts_real_world_formats(raw, expected):
    assert to_micros(raw) == expected


def test_float_is_rejected_outright():
    # 進到這裡的 float 已經失真，寧可報錯也不要默默收下
    with pytest.raises(MoneyError, match="float"):
        to_micros(100.1)


def test_precision_beyond_micros_is_an_error_not_a_rounding():
    with pytest.raises(MoneyError, match="精度"):
        to_micros("0.0000001")


@pytest.mark.parametrize("raw", ["", "   ", None, "abc", "1.2.3"])
def test_unparseable_values_raise(raw):
    with pytest.raises(MoneyError):
        to_micros(raw)


def test_quantize_is_the_only_way_to_lose_precision():
    assert quantize_micros(Decimal("0.00000055")) == 1


def test_summing_micros_has_no_drift():
    # 用 float 的話 0.1 加十次不會等於 1.0；整數 micros 一定會
    total = sum(to_micros("0.1") for _ in range(10))
    assert total == to_micros("1.0")
    assert from_micros(total) == Decimal("1")


def test_format_usd_pads_to_fixed_places():
    assert format_usd(to_micros("50.5")) == "50.50"
    assert format_usd(to_micros("20")) == "20.00"
    assert format_usd(to_micros("10.25"), places=4) == "10.2500"
