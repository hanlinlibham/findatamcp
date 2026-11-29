"""
Gangtise-first bridge for Tushare daily-bar APIs.

``TushareCache.cached_call`` asks this module first. For the APIs below it
fetches from Gangtise and returns a DataFrame in the *Tushare* schema, units
and row order, so every tool keeps working unchanged. Anything it can't serve
faithfully returns ``None`` and the call goes to Tushare as before.

Served (verified 2026-11-29 against Tushare, trade date 2026-11-27):

  api           Gangtise source      unit conversion to Tushare
  daily         kline/daily          vol 股→手 (÷100), amount 元→千元 (÷1000)
  index_daily   kline/daily          same as daily; SH/BJ indices only (SZ
                                     indices report board-wide turnover there)
  fund_daily    kline/daily          same as daily
  hk_daily      kline/daily          none (股, 港元)
  us_daily      kline/daily          none (股, 美元); NVDA ↔ NVDA.O via search

Falls back to Tushare when:
  - credentials missing or FINDATA_GANGTISE=0
  - unknown params (adj, ...), codes Gangtise doesn't take (.CSI, .SI …)
  - the range starts before Gangtise's history horizon (≈3 years on this
    account; older requests fail with 110003) or has no start and no limit
  - the request would exceed one 10k-row page
  - Gangtise errors or returns nothing

Not bridged on purpose: ``moneyflow`` (Tushare's net_mf_amount is a
different measure; Gangtise's per-size net flows sum to zero), ``sw_daily``
(callers read pe/pb/mv columns Gangtise doesn't return), ``daily_basic``.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from ..utils.gangtise_api import GangtiseError, get_client, has_credentials, rows

logger = logging.getLogger(__name__)

KLINE_FIELDS = ["securityCode", "tradeDate", "open", "high", "low", "close", "preClose",
                "change", "pctChange", "volume", "amount"]
MAX_ROWS = 9500


@dataclass(frozen=True)
class Spec:
    market: str                    # cn / hk / us — decides "today" and close time
    vol_div: float
    amt_div: float
    pct_col: str
    columns: tuple
    code_re: str
    whole_market: Optional[str] = None   # Gangtise token for trade_date-only calls
    drop_suspended: bool = True          # Tushare has no row for a suspended day


_CN_COLS = ("ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
            "change", "pct_chg", "vol", "amount")
SPECS: Dict[str, Spec] = {
    "daily": Spec("cn", 100, 1000, "pct_chg", _CN_COLS, r"^\d{6}\.(SH|SZ|BJ)$", "aShares"),
    # 深市指数(399xxx.SZ)不桥接：Gangtise 的成交量/额是全市场或板块口径(深证成指≈深市
    # 总成交、创业板指≈创业板总成交)，Tushare 是成分股口径，数字含义不同。
    "index_daily": Spec("cn", 100, 1000, "pct_chg", _CN_COLS, r"^\d{6}\.(SH|BJ)$", drop_suspended=False),
    "fund_daily": Spec("cn", 100, 1000, "pct_chg", _CN_COLS, r"^\d{6}\.(SH|SZ)$"),
    "hk_daily": Spec("hk", 1, 1, "pct_chg", _CN_COLS, r"^\d{4,5}\.HK$"),
    "us_daily": Spec("us", 1, 1, "pct_change",
                     ("ts_code", "trade_date", "close", "open", "high", "low", "pre_close",
                      "change", "pct_change", "vol", "amount"), r"^[A-Z]{1,6}$"),
}

# A bar for "today" is only final some time after the close; Tushare doesn't
# publish partial days, so neither do we.
_FINAL_AFTER = {"cn": ("Asia/Shanghai", "15:30"), "hk": ("Asia/Shanghai", "16:40"),
                "us": ("America/New_York", "16:30")}
_ALLOWED_PARAMS = {"ts_code", "trade_date", "start_date", "end_date", "limit", "offset", "fields"}

_stats: Counter = Counter()
_us_codes: Dict[str, Optional[str]] = {}
_us_lock = threading.Lock()


def enabled() -> bool:
    if (os.getenv("FINDATA_GANGTISE") or "auto").strip().lower() in ("0", "off", "false", "no"):
        return False
    return has_credentials()


def horizon_days() -> int:
    return int(os.getenv("GANGTISE_HISTORY_DAYS", "1090"))


def stats() -> Dict[str, int]:
    return dict(_stats)


def api_name_of(func: Callable) -> Optional[str]:
    """``pro.daily`` is ``functools.partial(query, 'daily')``."""
    args = getattr(func, "args", None)
    if args and isinstance(args[0], str):
        return args[0]
    return None


def _parse(d: Any) -> Optional[date]:
    s = str(d or "").strip().replace("-", "")
    if not s:
        return None
    try:
        return datetime.strptime(s[:8], "%Y%m%d").date()
    except ValueError:
        raise ValueError(f"bad date {d!r}")


def _now(market: str) -> datetime:
    return datetime.now(ZoneInfo(_FINAL_AFTER[market][0]))


def resolve_us(ticker: str) -> Optional[str]:
    """Tushare US ticker (NVDA) → Gangtise code (NVDA.O). Cached."""
    with _us_lock:
        if ticker in _us_codes:
            return _us_codes[ticker]
    code = None
    data = get_client().post("/open-reference/securities/search", {"keyword": ticker, "top": 10})
    for item in (data or {}).get("list") or []:
        g = str(item.get("gtsCode") or "")
        base, _, suffix = g.upper().partition(".")
        # 只认美国交易所后缀:.O 纳斯达克 / .N 纽交所 / .A 美交所(BRK 曾命中 BRK.LON)
        if base == ticker and suffix in ("O", "N", "A") and item.get("category") in ("stock", "dr", "fund"):
            code = g
            break
    with _us_lock:
        _us_codes[ticker] = code
    return code


def fetch(api_name: str, **params: Any) -> Optional[pd.DataFrame]:
    """Tushare-shaped DataFrame from Gangtise, or None to use Tushare."""
    spec = SPECS.get(api_name)
    if spec is None or set(params) - _ALLOWED_PARAMS:
        return None
    now = _now(spec.market)
    today = now.date()
    codes = [c.strip().upper() for c in str(params.get("ts_code") or "").split(",") if c.strip()]
    if codes:
        if not all(re.match(spec.code_re, c) for c in codes):
            return None
    elif not (params.get("trade_date") and spec.whole_market):
        return None

    limit = int(params.get("limit") or 0)
    offset = int(params.get("offset") or 0)
    if params.get("trade_date"):
        start = end = _parse(params["trade_date"])
    else:
        end = _parse(params.get("end_date")) or today
        start = _parse(params.get("start_date"))
        if start is None:
            if not limit:
                return None   # full history → Tushare
            start = end - timedelta(days=int((limit + offset) * 1.6) + 12)
    assert start is not None and end is not None
    if end < start:
        return None
    if start < today - timedelta(days=horizon_days()):
        _stats["fallback_horizon"] += 1
        return None
    n_codes = len(codes) if codes else 6000
    if n_codes * ((end - start).days * 0.72 + 1) > MAX_ROWS:
        return None

    back: Dict[str, str] = {}
    gts_codes: List[str] = []
    for c in codes:
        g = resolve_us(c) if spec.market == "us" else c
        if not g:
            return None
        gts_codes.append(g)
        back[g.upper()] = c

    data = get_client().post("/open-quote/kline/daily", {
        "startDate": start.isoformat(), "endDate": end.isoformat(), "limit": 10000,
        "securityList": gts_codes or [spec.whole_market], "fieldList": KLINE_FIELDS,
    })
    raw = rows(data)
    if not raw:
        return None
    df = pd.DataFrame(raw)
    out = pd.DataFrame({
        "ts_code": df["securityCode"].astype(str).str.upper().map(lambda g: back.get(g, g)),
        "trade_date": df["tradeDate"].astype(str).str.replace("-", "", regex=False),
        "open": pd.to_numeric(df["open"], errors="coerce"),
        "high": pd.to_numeric(df["high"], errors="coerce"),
        "low": pd.to_numeric(df["low"], errors="coerce"),
        "close": pd.to_numeric(df["close"], errors="coerce"),
        "pre_close": pd.to_numeric(df["preClose"], errors="coerce"),
        "change": pd.to_numeric(df["change"], errors="coerce"),
        spec.pct_col: pd.to_numeric(df["pctChange"], errors="coerce"),
        "vol": pd.to_numeric(df["volume"], errors="coerce") / spec.vol_div,
        "amount": pd.to_numeric(df["amount"], errors="coerce") / spec.amt_div,
    })
    out = out[out["close"].notna() & (out["close"] != 0)]
    if spec.drop_suspended:
        out = out[(out["vol"].fillna(0) > 0) | (out["amount"].fillna(0) > 0)]
    final_after = _FINAL_AFTER[spec.market][1]
    if now.strftime("%H:%M") < final_after:
        out = out[out["trade_date"] != today.strftime("%Y%m%d")]
    out = out.sort_values(["trade_date", "ts_code"], ascending=[False, True]).reset_index(drop=True)
    if offset:
        out = out.iloc[offset:]
    if limit:
        out = out.iloc[:limit]
    out = out[list(spec.columns)]
    fields = [f.strip() for f in str(params.get("fields") or "").split(",") if f.strip()]
    if fields:
        out = out[[f for f in fields if f in out.columns]]
    if out.empty:
        return None
    out = out.reset_index(drop=True)
    out.attrs["source"] = "gangtise"
    return out


def try_fetch(api_name: Optional[str], args: tuple, kwargs: dict) -> Optional[pd.DataFrame]:
    """Bridge entry for the cache: never raises, None means use Tushare."""
    if not api_name or api_name not in SPECS or args or not enabled():
        return None
    try:
        df = fetch(api_name, **kwargs)
    except (GangtiseError, ValueError, KeyError, OSError, Exception) as exc:  # noqa: BLE001
        _stats["fallback_error"] += 1
        logger.warning("gangtise %s failed, falling back to tushare: %s", api_name, str(exc)[:160])
        return None
    _stats["served" if df is not None else "fallback_unsupported"] += 1
    return df
