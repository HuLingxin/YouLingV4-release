# -*- coding: utf-8 -*-
"""推送 K 线图的数据准备（纯计算，无 Qt 依赖）。

- 取每只股票最近 ``lookback`` 根日线（复权口径由调用方传入，与选股一致）。
- 盘中把当日实时行情定格成最后一根 K 线：本地日线已有当日则覆盖，没有则补一根。
  “定格”指推送那一刻算一次，之后不再随盘中变化刷新。
"""
from datetime import datetime

from domain.calendar import is_trade_day

DEFAULT_DISPLAY_BARS = 20
DEFAULT_LOOKBACK_BARS = 80

_KEYS = {
    "open": ("open",),
    "high": ("high",),
    "low": ("low",),
    "close": ("close", "price"),
    "vol": ("vol", "volume"),
    "amount": ("amount", "turnover"),
}


def _to_float(value, default=0.0):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f != f:  # NaN
        return default
    return f


def _norm_date(value):
    """各类日期写法 → YYYYMMDD（取前 8 位数字）。"""
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else ""


def _first(record, keys, default=None):
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def _records(source):
    """DataFrame / 记录列表 → dict 列表；无法解析时返回 []。"""
    if source is None:
        return []
    if hasattr(source, "to_dict"):
        try:
            rows = source.to_dict("records")
        except Exception:
            return []
    else:
        try:
            rows = list(source)
        except TypeError:
            return []
    return [r for r in rows if isinstance(r, dict)]


def normalize_bars(source) -> list:
    """日线数据 → [{date, open, high, low, close, vol, amount}, ...]，按日期升序。"""
    out = []
    for rec in _records(source):
        date = _norm_date(_first(rec, ("date", "datetime", "day", "time"), ""))
        if not date:
            continue
        bar = {"date": date}
        for name, keys in _KEYS.items():
            bar[name] = _to_float(_first(rec, keys, 0))
        if bar["close"] <= 0 or bar["high"] <= 0 or bar["low"] <= 0:
            continue
        if bar["open"] <= 0:
            bar["open"] = bar["close"]
        out.append(bar)
    out.sort(key=lambda b: b["date"])
    return out


def _quote_bar(quote, date) -> dict:
    """实时行情 → 当日 K 线；价格无效时返回 {}。"""
    price = _to_float(_first(quote, ("price", "close", "lastPrice"), 0))
    if price <= 0:
        return {}
    open_ = _to_float(_first(quote, ("open",), 0)) or price
    high = _to_float(_first(quote, ("high",), 0)) or max(open_, price)
    low = _to_float(_first(quote, ("low",), 0)) or min(open_, price)
    return {
        "date": date,
        "open": open_,
        "high": max(high, open_, price),
        "low": min(low, open_, price),
        "close": price,
        # 单位口径：provider 约定实时 vol 为「股」，日线为「手」，这里要除回手，
        # 否则当日量柱会是历史量柱的 100 倍（推送图成交量副图被一根柱子顶满）。
        "vol": _to_float(_first(quote, ("vol", "volume"), 0)) / 100.0,
        "amount": _to_float(_first(quote, ("amount", "turnover"), 0)),
    }


def merge_today_bar(bars: list, quote, date: str) -> list:
    """实时行情并入日线：已有当日柱则覆盖高低收/量，否则在末尾补一根。"""
    bar = _quote_bar(quote or {}, date)
    if not bar:
        return bars
    if bars and bars[-1]["date"] == date:
        last = dict(bars[-1])
        last["high"] = max(_to_float(last.get("high")), bar["high"])
        last["low"] = min(_to_float(last.get("low"), bar["low"]), bar["low"])
        last["close"] = bar["close"]
        if bar["vol"]:
            last["vol"] = bar["vol"]
        if bar["amount"]:
            last["amount"] = bar["amount"]
        return bars[:-1] + [last]
    if bars and bar["date"] < bars[-1]["date"]:
        return bars
    return bars + [bar]


def _load_bars(provider, code, lookback, adjust):
    try:
        df = provider.get_kline(code, lookback, adjust=adjust)
    except TypeError:
        try:
            df = provider.get_kline(code, lookback)
        except Exception:
            return []
    except Exception:
        return []
    return normalize_bars(df)


def prepare_push_bars(provider, codes, adjust="none", *,
                      display_bars=DEFAULT_DISPLAY_BARS,
                      lookback=DEFAULT_LOOKBACK_BARS,
                      now=None, realtime=None) -> dict:
    """按代码准备推送用日线（含当日定格柱），返回 {code: [bar, ...]}。

    保留足够历史（display_bars + 20 根）供图上均线在窗口起点仍可计算；
    取不到日线的代码不返回。
    """
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes or provider is None:
        return {}
    now_dt = now or datetime.now()
    date = now_dt.strftime("%Y%m%d")
    trade = is_trade_day(now_dt)
    if realtime is None and trade:
        try:
            realtime = provider.get_realtime_quotes(codes) or {}
        except Exception:
            realtime = {}
    if not trade:
        # 非交易日没有“当日”柱：避免把上一交易日快照伪造成今天的新 K 线
        realtime = {}
    keep = max(int(display_bars) + 20, 21)
    out = {}
    for code in codes:
        bars = _load_bars(provider, code, lookback, adjust)
        quote = (realtime or {}).get(code)
        if quote:
            bars = merge_today_bar(bars, quote, date)
        if bars:
            out[code] = bars[-keep:]
    return out
