"""2026-11-29 fixes found while auditing the voice front desk:

* get_latest_daily_close summary turnover was ÷1e4 for every market (A-share
  10× too big, HK/US 10000× too big) — units verified against vol×price.
* get_sector_top_stocks mapped 医药→医药商业Ⅱ, 汽车→汽车服务Ⅱ (preferred level 2
  by fuzzy name) — now SW2021 index_classify, exact > substring, highest level.
"""
from __future__ import annotations

import pandas as pd
import pytest

from findatamcp.tools.market_data import format_amount_yi
from findatamcp.tools.market_flow import resolve_sw_index

# Rows as returned by pro.index_classify(src="SW2021") on 2026-11-29.
SW = pd.DataFrame([
    ("801880.SI", "汽车", "L1"), ("801092.SI", "汽车服务", "L2"), ("801093.SI", "汽车零部件", "L2"),
    ("801150.SI", "医药生物", "L1"), ("801154.SI", "医药商业", "L2"),
    ("801110.SI", "家用电器", "L1"), ("801111.SI", "白色家电", "L2"),
    ("801125.SI", "白酒Ⅱ", "L2"), ("801126.SI", "非白酒", "L2"), ("851251.SI", "白酒Ⅲ", "L3"),
    ("801081.SI", "半导体", "L2"), ("850813.SI", "半导体材料", "L3"),
    ("801950.SI", "煤炭", "L1"), ("801951.SI", "煤炭开采", "L2"),
    ("801780.SI", "银行", "L1"), ("801192.SI", "银行Ⅱ", "L2"),
    ("801740.SI", "国防军工", "L1"), ("801745.SI", "军工电子Ⅱ", "L2"),
], columns=["index_code", "industry_name", "level"])


@pytest.mark.parametrize("query, code", [
    ("汽车", "801880.SI"), ("医药", "801150.SI"), ("家电", "801110.SI"), ("白酒", "801125.SI"),
    ("半导体", "801081.SI"), ("煤炭", "801950.SI"), ("银行", "801780.SI"), ("军工", "801740.SI"),
    ("汽车行业", "801880.SI"), ("银行板块", "801780.SI"),
])
def test_resolve_sw_index(query, code):
    got = resolve_sw_index(SW, query)
    assert got is not None and got[0] == code


def test_resolve_sw_index_no_match():
    assert resolve_sw_index(SW, "量子计算") is None


@pytest.mark.parametrize("amount, asset, text", [
    (929777242.1442, "index", "9297.77亿"),      # 上证 2026-11-27, 千元
    (9033128.096, "stock", "90.33亿"),          # 兆易创新, 千元
    (12369926.692, "fund", "123.70亿"),         # 510300, 千元
    (12403560872.65, "hk", "124.04亿港元"),     # 00700.HK, 元
    (8122578706.7, "us", "81.23亿美元"),        # AAPL, 美元
    (None, "stock", "N/A"), (float("nan"), "stock", "N/A"), (123.0, "global_index", "N/A"),
])
def test_format_amount_yi(amount, asset, text):
    assert format_amount_yi(amount, asset) == text
