# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 只加不删：engine/fear_greed.py（V1）与推送的 V1 回退路径原样保留
#  · 不注入 EmotionService 就完全不生效；删掉 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-intraday-push.md §回滚
# ═══════════════════════════════════════════════════════════════════════════
"""盘中口径：全市场实时行情 + 本地日线 → **当日** V2 快照。

口径与边界（与盘后回放共用同一条打分链，不是第二套算法）：
  1) 当日 bar 由实时行情拼（open/high/low/price/amount），不必等日线落盘；
  2) 当日 raw 追加到 series.jsonl 的**历史 raw** 之后，统一交给 EmotionEngine 算
     分位 / EMA / 等级 / 趋势 —— 盘中与盘后同一套口径，不存在两份算法；
  3) 成交额按**盘中当前时刻**折算成「全天口径」：activity / volume_breadth 的当日量纲
     必须与历史全天成交额可比，否则 10:00 的累计额会被当成"全天 0.1 倍量"而误判成
     极度恐慌。折算倍数封顶 config.INTRADAY_MAX_SCALE（开盘一小段线性外推失真太大）；
  4) 只写 data/emotion/intraday.json，**绝不写 series.jsonl**：半日值不能污染回放序列；
  5) 上证指数没有盘中价可用 → 当日 vol20 / index_pct 保持缺失（不填 0），置信度会
     体现成 7/8；收盘后的日线口径才是最终值。
"""

from datetime import datetime

import pandas as pd

from domain.calendar import is_trade_day

from engine import market_session

from . import config, extract, store
from .features import EmotionFeatureEngine

_TRADING_MINUTES = 240.0      # 09:30-11:30 + 13:00-15:00
_OPEN_MIN = 9 * 60 + 30
_AM_END_MIN = 11 * 60 + 30
_PM_START_MIN = 13 * 60
_CLOSE_MIN = 15 * 60
_AM_MINUTES = float(_AM_END_MIN - _OPEN_MIN)


def _elapsed_minutes(now: datetime) -> float:
    """已交易分钟数（午休不计入）。"""
    minutes = now.hour * 60 + now.minute + now.second / 60.0
    if minutes <= _OPEN_MIN:
        return 0.0
    if minutes >= _CLOSE_MIN:
        return _TRADING_MINUTES
    if minutes <= _AM_END_MIN:
        return minutes - _OPEN_MIN
    if minutes < _PM_START_MIN:
        return _AM_MINUTES
    return _AM_MINUTES + (minutes - _PM_START_MIN)


def session_fraction(now: datetime = None) -> float:
    """已交易时长占比（0~1）＝盘中累计额的折算系数。

    开盘前返回 0.0（＝还不知道，调用方按"不折算"处理）；收盘后返回 1.0
    （盘后跑这条路径时实时快照本身就是全天数据，系数必须是 1）。
    """
    now = now or datetime.now()
    return max(_elapsed_minutes(now) / _TRADING_MINUTES, 0.0)


def in_session(now: datetime = None) -> bool:
    """是否处在可出「盘中当日值」的时段（交易日 09:30~15:00，含午休）。

    判据收口到 engine/market_session.in_intraday_session（盘中刷新簇共用一份），
    本函数名与语义保持不变，既有调用方与测试无需改动。
    """
    return market_session.in_intraday_session(now)


def amount_scale(now: datetime = None) -> float:
    """成交额折算倍数（1.0 = 不折算），已按 config.INTRADAY_MAX_SCALE 封顶。"""
    frac = session_fraction(now)
    if frac <= 0.0 or frac >= 1.0:
        return 1.0
    return min(1.0 / frac, float(config.INTRADAY_MAX_SCALE))


def inject_today(bars_by_code: dict, quotes: dict, today: str, scale: float = 1.0) -> int:
    """把实时行情拼成「当日 bar」接到本地日线尾部（内存内，不落盘）。返回注入只数。

    · 只处理「实时价 > 0」的股票：没有价的不造 bar（缺失必须可见，见 plan §4.7）；
    · amount 按 scale 折算成全天口径，与历史行的量纲一致（见本文件开头第 3 条）；
    · 本地已存在当日 bar 时会被实时行覆盖（盘中不重复计一天）。
    """
    injected = 0
    for code, df in bars_by_code.items():
        quote = quotes.get(code)
        if not quote or df is None or len(df) == 0:
            continue
        try:
            price = float(quote.get("price") or 0.0)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        try:
            row = {
                "date": today,
                "open": float(quote.get("open") or price),
                "high": float(quote.get("high") or price),
                "low": float(quote.get("low") or price),
                "close": price,
                "amount": float(quote.get("amount") or 0.0) * float(scale),
                "vol": float(quote.get("vol") or 0.0),
            }
        except (TypeError, ValueError):
            continue
        try:
            keep = df[df["date"].astype(str) < today]
            bars_by_code[code] = pd.concat([keep, pd.DataFrame([row])], ignore_index=True)
        except Exception:
            continue
        injected += 1
    return injected


def quote_amounts(quotes: dict) -> dict:
    """实时快照的成交额构成（折算前的**累计额**，留痕用）：total / up / down。"""
    total = up = down = 0.0
    for quote in (quotes or {}).values():
        try:
            amount = float(quote.get("amount") or 0.0)
            price = float(quote.get("price") or 0.0)
            prev = float(quote.get("prev_close") or 0.0)
        except (TypeError, ValueError):
            continue
        total += amount
        if price <= 0 or prev <= 0:
            continue
        if price > prev:
            up += amount
        elif price < prev:
            down += amount
    return {"total": total, "up": up, "down": down}


def _fetch_quotes(provider, quotes_fetcher, codes):
    """取实时行情：优先注入的取数器（与 V1 同一套带预算/多来源的取法），否则用 provider。"""
    getter = quotes_fetcher or getattr(provider, "get_realtime_quotes", None)
    if not callable(getter):
        return {}
    try:
        return getter(codes) or {}
    except Exception:
        return {}


def compute_intraday(engine, provider, tdx_path, *, now: datetime = None, quotes: dict = None,
                     quotes_fetcher=None, bars: int = None, root=None, log=None,
                     heartbeat=None, save: bool = True) -> dict:
    """算当日盘中快照 → snapshot dict；取不到行情 / 不在时段内时返回 {"error": ...}。"""
    say = log or (lambda _m: None)
    now = now or datetime.now()
    if not in_session(now):
        return {"error": "not_in_session", "hint": "盘中口径只在交易日 09:30~15:00 出值"}
    today = now.strftime("%Y%m%d")
    codes = extract.load_universe(provider)
    if not codes:
        return {"error": "no_universe"}
    if quotes is None:
        quotes = _fetch_quotes(provider, quotes_fetcher, codes)
    if not quotes:
        return {"error": "no_quotes", "hint": "实时行情不可用（0 条）"}
    bars_n = int(bars or config.INTRADAY_BARS)
    bars_map = extract.load_bars(provider, codes, bars_n, heartbeat=heartbeat)
    if not bars_map:
        return {"error": "no_bars"}
    frac = session_fraction(now)
    scale = amount_scale(now)
    capped = 0.0 < frac < (1.0 / float(config.INTRADAY_MAX_SCALE))
    active = inject_today(bars_map, quotes, today, scale=scale)
    if active < config.INTRADAY_MIN_ACTIVE:
        return {"error": "too_few_active", "active": active,
                "min": config.INTRADAY_MIN_ACTIVE}
    dates = [d for d in extract.build_dates(bars_map) if d < today][-int(config.INTRADAY_DATES):]
    if len(dates) < 62:      # momentum_60 需要 60 个滞后点
        return {"error": "short_history", "dates": len(dates)}
    dates.append(today)

    xdxr = extract.load_xdxr(tdx_path, list(bars_map.keys()), heartbeat=heartbeat)
    names = extract.load_name_map(provider)
    index_close = extract.load_index_close(provider, bars=bars_n)
    index_extra = {}
    for code in (config.LARGE_CAP_INDEX, config.SMALL_CAP_INDEX):
        series = extract.load_index_close(provider, code, bars=bars_n)
        if series is not None and len(series):
            index_extra[code] = series

    feature_engine = EmotionFeatureEngine(log=say)
    raw_by_date = feature_engine.compute_series(
        bars_map, dates, xdxr_by_code=xdxr, index_close=index_close,
        index_extra=index_extra, name_by_code=names, heartbeat=heartbeat)
    item = raw_by_date.get(today) or {}
    raw = dict(item.get("raw") or {})
    meta = dict(item.get("meta") or {})
    if not raw:
        return {"error": "no_today_row"}

    rows = [r for r in store.load_series(root) if str(r.get("date")) != today]
    rows.append({"date": today, "raw": raw, "meta": meta,
                 "fingerprint": store.source_fingerprint()})
    snaps = engine._snapshots(rows, universe="intraday", timeframe="1d")
    if not snaps:
        return {"error": "no_snapshot"}
    snap = dict(snaps[-1])
    amounts = quote_amounts(quotes)
    stamp = now.strftime("%H:%M:%S")
    snap["intraday"] = True
    snap["quote_at"] = stamp
    snap["session_frac"] = round(frac, 4)
    snap["amount_scale"] = round(scale, 3)
    snap["scale_capped"] = bool(capped)
    # raw 里补两份口径：×scale 后的是「全天估算」（用于打分），so_far 是实时累计（留痕）
    snap["raw"] = dict(raw, amount_so_far=amounts["total"],
                       up_amount_so_far=amounts["up"], down_amount_so_far=amounts["down"])
    snap["meta"] = dict(snap.get("meta") or {}, **{
        "intraday": True, "quote_at": stamp, "session_frac": round(frac, 4),
        "amount_scale": round(scale, 3), "scale_capped": bool(capped),
        # 指数没有盘中价 → 当日 vol20 / index_pct 缺失（不填 0），置信度会低一档
        "index_intraday_missing": True,
    })
    if save:
        try:
            store.save_intraday(snap, root)
        except Exception as exc:
            say("[贪恐V2] 盘中快照落盘失败（忽略）: %s" % exc)
    say("[贪恐V2] 盘中快照 %s score=%s %s（实时 %s，折算×%.2f%s，活跃 %d）"
        % (today, snap.get("score"), snap.get("level") or "", stamp, scale,
           "·封顶" if capped else "", active))
    return snap