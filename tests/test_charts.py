"""長條的寬度。

固定上限 15px 的時候，格子一寬長條就變成細棍子 —— 13 桶時填充率只剩 19%，
畫面看起來像資料缺了一半，而資料其實是滿的。這裡釘死「密度跟桶數無關」。
"""

from __future__ import annotations

import pytest

from app import charts


def slot_for(buckets: int) -> float:
    """繪圖區平均分給每個桶的寬度，跟 charts.flows 算的一樣。"""
    return (charts.W - charts.ML - charts.MR) / buckets


@pytest.mark.parametrize("buckets", [13, 20, 26, 40, 57, 70, 100])
def test_bar_fills_a_consistent_share_of_its_slot(buckets):
    """填充率不隨桶數飄 —— 這是「細棍子」那個毛病的反面。"""
    slot = slot_for(buckets)
    assert 0.50 <= charts.bar_width(slot) / slot <= 0.65


def test_wide_slots_stop_growing_at_the_cap():
    """桶很少的時候長條不能一路肥到佔滿格子。"""
    assert charts.bar_width(slot_for(4)) == 96.0


def test_dense_charts_keep_a_visible_bar():
    """桶多到擠不下時仍然畫得出來，不會細到看不見。"""
    assert charts.bar_width(slot_for(400)) >= 6.0


def test_breakdown_keeps_the_width_it_already_had():
    """抽成共用函式不改 breakdown 的行為 —— 它本來就是這個算法。"""
    for buckets in (6, 13, 26):
        slot = (charts.NARROW - charts.ML - charts.MR) / buckets
        expected = max(6.0, min(96.0, slot - min(48.0, slot * 0.45)))
        assert charts.bar_width(slot) == expected
