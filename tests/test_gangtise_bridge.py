"""Gangtise-first bridge: Tushare-shaped output, units, and fallback rules.

Fixture values are real Gangtise rows for 2026-11-27; the expected Tushare
numbers were read from pro.daily / index_daily / fund_daily the same day.
"""

import asyncio
import functools
from datetime import datetime

import pandas as pd
import pytest

from findatamcp.cache import gangtise_bridge as gb
from findatamcp.cache.tushare_cache import TushareCache

FIELDS = gb.KLINE_FIELDS
MAOTAI = [["600519.SH", "2026-11-26", 1470.0, 1473.0, 1456.0, 1469.0, 1474.84, -5.84, -0.396, 3240848, 4747727455.0],
          ["600519.SH", "2026-11-27", 1469.99, 1481.41, 1452.99, 1472.36, 1469.0, 3.36, 0.2287, 3980835, 5849112431.0]]


class FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def post(self, path, body):
        self.calls.append((path, body))
        r = self.routes[path]
        return r(body) if callable(r) else r


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GANGTISE_ACCESS_KEY", "ak")
    monkeypatch.setenv("GANGTISE_SECRET_KEY", "sk")
    monkeypatch.delenv("FINDATA_GANGTISE", raising=False)
    gb._stats.clear()
    gb._us_codes.clear()
    fake = FakeClient({"/open-quote/kline/daily": {"fieldList": FIELDS, "list": MAOTAI}})
    monkeypatch.setattr(gb, "get_client", lambda: fake)
    # pin "now" to after the close on 2026-11-29 so the horizon/partial-day rules are stable
    monkeypatch.setattr(gb, "_now", lambda market: datetime(2026, 11, 29, 18, 0, tzinfo=gb.ZoneInfo("Asia/Shanghai")))
    return fake


def test_daily_matches_tushare_units_and_order(client):
    df = gb.fetch("daily", ts_code="600519.SH", start_date="20261126", end_date="20261127")
    assert list(df.columns) == list(gb._CN_COLS)
    assert df["trade_date"].tolist() == ["20261127", "20261126"]          # Tushare: newest first
    row = df.iloc[0]
    assert row["vol"] == pytest.approx(39808.35)                           # 手
    assert row["amount"] == pytest.approx(5849112.431)                     # 千元
    assert df.attrs["source"] == "gangtise"
    body = client.calls[0][1]
    assert body["startDate"] == "2026-11-26" and body["securityList"] == ["600519.SH"]


def test_limit_without_dates_picks_a_window_and_trims(client):
    df = gb.fetch("daily", ts_code="600519.SH", limit=1)
    assert len(df) == 1 and df.iloc[0]["trade_date"] == "20261127"
    assert client.calls[0][1]["endDate"] == "2026-11-29"


def test_fields_filter(client):
    df = gb.fetch("daily", ts_code="600519.SH", limit=2, fields="trade_date,close")
    assert list(df.columns) == ["trade_date", "close"]


def test_unfinished_today_bar_is_dropped(client, monkeypatch):
    monkeypatch.setattr(gb, "_now", lambda m: datetime(2026, 11, 27, 14, 0, tzinfo=gb.ZoneInfo("Asia/Shanghai")))
    df = gb.fetch("daily", ts_code="600519.SH", start_date="20261126", end_date="20261127")
    assert df["trade_date"].tolist() == ["20261126"]


def test_suspended_rows_dropped_for_stocks(client):
    client.routes["/open-quote/kline/daily"] = {"fieldList": FIELDS, "list": MAOTAI + [
        ["002717.SZ", "2026-11-27", 3.1, 3.1, 3.1, 3.1, 3.1, 0, 0, 0, 0.0]]}
    df = gb.fetch("daily", trade_date="20261127")
    assert "002717.SZ" not in set(df["ts_code"])
    assert client.calls[0][1]["securityList"] == ["aShares"]


@pytest.mark.parametrize("api,params", [
    ("daily", dict(ts_code="600519.SH")),                                  # full history
    ("daily", dict(ts_code="600519.SH", start_date="20200101", end_date="20201231")),  # beyond horizon
    ("daily", dict(ts_code="600519.SH", adj="qfq", limit=5)),             # unknown param
    ("index_daily", dict(ts_code="399006.SZ", limit=5)),                  # SZ index: different turnover basis
    ("index_daily", dict(ts_code="930050.CSI", limit=5)),                 # code Gangtise doesn't take
    ("fund_daily", dict(trade_date="20261127")),                          # whole-market only for stocks
    ("daily_basic", dict(ts_code="600519.SH", limit=5)),                  # not bridged
    ("moneyflow", dict(ts_code="600519.SH", limit=5)),                    # different net_mf measure
])
def test_unsupported_requests_go_to_tushare(client, api, params):
    assert gb.fetch(api, **params) is None
    assert client.calls == []


def test_us_ticker_mapped_both_ways(client):
    client.routes["/open-reference/securities/search"] = {"list": [
        {"gtsCode": "BRK.LON", "category": "stock"}, {"gtsCode": "NVDA.O", "category": "stock"}]}
    client.routes["/open-quote/kline/daily"] = {"fieldList": FIELDS, "list": [
        ["NVDA.O", "2026-11-27", 151.895, 151.98, 145.39, 150.49, 149.3, 1.19, 0.7971, 185759641, 27653370000.0]]}
    df = gb.fetch("us_daily", ts_code="NVDA", limit=1)
    assert df.iloc[0]["ts_code"] == "NVDA" and "pct_change" in df.columns
    assert df.iloc[0]["amount"] == pytest.approx(27653370000.0)           # 美元, no conversion
    assert client.calls[-1][1]["securityList"] == ["NVDA.O"]


def test_us_non_us_exchange_is_not_accepted(client):
    client.routes["/open-reference/securities/search"] = {"list": [{"gtsCode": "BRK.LON", "category": "stock"}]}
    assert gb.fetch("us_daily", ts_code="BRK", limit=1) is None


def test_try_fetch_never_raises_and_respects_switch(client, monkeypatch):
    def boom(body):
        raise gb.GangtiseError("upstream", "999999")
    client.routes["/open-quote/kline/daily"] = boom
    assert gb.try_fetch("daily", (), {"ts_code": "600519.SH", "limit": 1}) is None
    assert gb.stats()["fallback_error"] == 1
    monkeypatch.setenv("FINDATA_GANGTISE", "0")
    assert not gb.enabled()


def test_cache_uses_bridge_then_tushare(client):
    called = []

    def query(api_name, **kw):
        called.append(api_name)
        return pd.DataFrame({"ts_code": ["600519.SH"]})

    class Pro:
        daily = functools.partial(query, "daily")
        daily_basic = functools.partial(query, "daily_basic")

    cache = TushareCache()
    df = asyncio.run(cache.cached_call(Pro.daily, cache_type="daily", ts_code="600519.SH", limit=2))
    assert df.attrs.get("source") == "gangtise" and called == []
    asyncio.run(cache.cached_call(Pro.daily_basic, cache_type="daily", ts_code="600519.SH", limit=2))
    assert called == ["daily_basic"]


# ── board-aware limit counting (market summary) ─────────────────────

def test_limit_hits_respect_board_limits():
    from findatamcp.tools.market_statistics import count_limit_hits
    df = pd.DataFrame({
        "ts_code":   ["600001.SH", "300001.SZ", "300002.SZ", "688001.SH", "830001.BJ", "600002.SH", "600003.SH", "301001.SZ"],
        "pre_close": [10.00,       10.00,       10.00,       50.00,       10.00,       3.13,        10.00,       20.00],
        "close":     [11.00,       11.60,       12.00,       60.00,       13.00,       3.44,        9.00,        60.00],
        "pct_chg":   [10.0,        16.0,        20.0,        20.0,        30.0,        9.904,       -10.0,       200.0],
    })
    # 主板10%✓ 创业板16%✗ 创业板20%✓ 科创20%✓ 北交所30%✓ 低价股9.90%(=涨停价3.44)✓ 主板跌停✓ 新股+200%不计
    assert count_limit_hits(df) == (5, 1)


def test_st_limits_by_board_and_date():
    from findatamcp.tools.market_statistics import count_limit_hits
    five = pd.DataFrame({"ts_code": ["600004.SH"], "pre_close": [4.00], "close": [4.20], "pct_chg": [5.0]})
    ten = pd.DataFrame({"ts_code": ["600004.SH"], "pre_close": [4.00], "close": [4.40], "pct_chg": [10.0]})
    cyb = pd.DataFrame({"ts_code": ["300004.SZ"], "pre_close": [4.00], "close": [4.80], "pct_chg": [20.0]})
    st = {"600004.SH", "300004.SZ"}
    assert count_limit_hits(five, st, "20260603") == (1, 0)    # 主板 ST,调整前 5%
    assert count_limit_hits(five, st, "20261127") == (0, 0)    # 调整后 5% 不是涨停
    assert count_limit_hits(ten, st, "20261127") == (1, 0)     # 调整后 10%
    assert count_limit_hits(cyb, st, "20260603") == (1, 0)     # 创业板 ST 一直 20%
