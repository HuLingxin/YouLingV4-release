# -*- coding: utf-8 -*-
"""规则回测引擎：按用户确认的买卖规则模拟历史交易。"""
from dataclasses import dataclass, field
import re
import random
from datetime import datetime
from datetime import timedelta

from domain.calendar import next_trade_day
from domain.calendar import is_trade_day
from domain import limit_price as limit_price_mod
from engine.history_archive import load_analysis_meta, load_day


@dataclass
class RuleTrade:
    code: str
    name: str
    u_date: str
    p_date: str
    buy_date: str
    buy_price: float
    sell_date: str
    sell_price: float
    gross_return_pct: float = 0.0
    fee_pct: float = 0.0
    net_return_pct: float | None = None
    skipped_reason: str = ""


@dataclass
class RuleBacktestResult:
    strategy_name: str
    start: str
    end: str
    capital: float
    trades: list = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    equity_curve: list = field(default_factory=list)
    verdict: dict = field(default_factory=dict)
    cancelled: bool = False

    def __post_init__(self):
        if not self.equity_curve:
            self.equity_curve = [(self.start, self.capital)]


def _limit_level(code: str) -> float:
    """板级比例常量（1.095 / 1.195 / 1.295）——保留为兼容包装，口径已收口到 domain/limit_price。"""
    return limit_price_mod.up_threshold(limit_price_mod.get_limit_pct(code), 0.0)


def is_limit_up(code: str, close: float, prev_close: float) -> bool:
    """是否涨停（转调 domain/limit_price，行为与旧实现逐位一致）。"""
    return limit_price_mod.is_limit_up(code, prev_close, close)


def is_limit_down(code: str, close: float, prev_close: float) -> bool:
    """是否跌停（转调 domain/limit_price，行为与旧实现逐位一致）。"""
    return limit_price_mod.is_limit_down(code, prev_close, close)


def next_trade_day_str(date_str: str) -> str:
    return next_trade_day(datetime.strptime(date_str, "%Y%m%d")).strftime("%Y%m%d")


def normalize_dates(df):
    return [str(d).replace("-", "")[:8] for d in df["date"].values]


def find_date_idx(df, date_str: str):
    if df is None or "date" not in df.columns:
        return None
    dates = normalize_dates(df)
    for i, d in enumerate(dates):
        if d == date_str:
            return i
    return None


def reconstruct_u_date(df, p_date: str, tag: str):
    idx = find_date_idx(df, p_date)
    if idx is None:
        return None
    m = re.match(r"(\d+)", tag or "")
    if not m:
        return None
    dist = int(m.group(1))
    u_idx = idx - dist
    if u_idx < 0:
        return None
    return normalize_dates(df)[u_idx]


def cumulative_decline(df, u_date: str, p_date: str):
    u_idx = find_date_idx(df, u_date)
    p_idx = find_date_idx(df, p_date)
    if u_idx is None or p_idx is None or p_idx - 1 < u_idx:
        return None
    u_close = float(df.iloc[u_idx]["close"])
    prev_close = float(df.iloc[p_idx - 1]["close"])
    if u_close <= 0:
        return None
    return (prev_close / u_close - 1.0) * 100.0


def rank_signals(signals, kline_by_code, rng):
    rows = []
    for sig in signals:
        code = str(sig.get("code") or "")
        if not code or code.startswith("688"):
            continue
        df = kline_by_code.get(code)
        if df is None:
            continue
        u_date = reconstruct_u_date(df, sig.get("date", ""), sig.get("tag", ""))
        if not u_date:
            continue
        decline = cumulative_decline(df, u_date, sig.get("date", ""))
        if decline is None:
            continue
        rows.append((decline, sig, u_date))
    rows.sort(key=lambda x: (x[0], rng.random()))
    return [{"signal": sig, "u_date": u_date, "decline": d}
            for d, sig, u_date in rows]


def _exit_price_for_day(df, idx, code, buy_price):
    """按用户确认的次日卖出规则，从日线 OHLC 估算成交价。

    优先级：跳空低开 <= -2.2% -> -3%；否则盘中触及 -2.2% -> -2.2%；
    否则收盘 > +2% -> 收盘；否则盘中触及 +2% -> +2%；否则收盘。
    """
    open_price = float(df.iloc[idx]["open"])
    high_price = float(df.iloc[idx]["high"])
    low_price = float(df.iloc[idx]["low"])
    close_price = float(df.iloc[idx]["close"])

    stop_price = buy_price * 0.978
    target_price = buy_price * 1.02

    if open_price < stop_price:
        return buy_price * 0.97
    if low_price <= stop_price:
        return stop_price
    if close_price > target_price:
        return close_price
    if high_price > target_price:
        return target_price
    return close_price


def simulate_trade(df, row, capital, fee_config,
                   skip_limit_up: bool,
                   limit_down_next_open: bool,
                   skip_suspension: bool):
    sig = row["signal"]
    p_date = sig.get("date", "")
    p_idx = find_date_idx(df, p_date)
    if p_idx is None:
        return None
    if p_idx == 0:
        return None

    buy_price = float(df.iloc[p_idx]["close"])
    prev_close = float(df.iloc[p_idx - 1]["close"])
    code = sig.get("code", "")

    if skip_limit_up and is_limit_up(code, buy_price, prev_close):
        return None
    if skip_suspension and find_date_idx(df, p_date) is None:
        return None

    sell_date = next_trade_day_str(p_date)
    sell_idx = find_date_idx(df, sell_date)
    if sell_idx is None:
        return None

    deferred_to_open = False
    while limit_down_next_open:
        sell_open = float(df.iloc[sell_idx]["open"])
        sell_prev_idx = sell_idx - 1
        sell_prev_close = (
            float(df.iloc[sell_prev_idx]["close"]) if sell_prev_idx >= 0
            else sell_open
        )
        if not is_limit_down(code, sell_open, sell_prev_close):
            break
        next_date = next_trade_day_str(sell_date)
        next_idx = find_date_idx(df, next_date)
        if next_idx is None:
            return None
        sell_date = next_date
        sell_idx = next_idx
        deferred_to_open = True

    if deferred_to_open:
        sell_price = float(df.iloc[sell_idx]["open"])
    else:
        sell_price = _exit_price_for_day(df, sell_idx, code, buy_price)

    if buy_price <= 0:
        return None
    gross = (sell_price / buy_price - 1.0) * 100.0

    buy_amount = capital
    buy_commission = max(buy_amount * fee_config["commission_rate"],
                         fee_config["commission_min"])
    sell_amount = buy_amount * (1.0 + gross / 100.0)
    sell_commission = max(sell_amount * fee_config["commission_rate"],
                          fee_config["commission_min"])
    stamp = sell_amount * fee_config["stamp_tax"]
    fee_pct = fee_config["slippage_pct"] + (
        (buy_commission + sell_commission + stamp) / buy_amount * 100.0
    )
    net = gross - fee_pct

    return RuleTrade(
        code=code,
        name=sig.get("name", ""),
        u_date=row["u_date"],
        p_date=p_date,
        buy_date=p_date,
        buy_price=round(buy_price, 4),
        sell_date=sell_date,
        sell_price=round(sell_price, 4),
        gross_return_pct=round(gross, 4),
        fee_pct=round(fee_pct, 4),
        net_return_pct=round(net, 4),
    )


class RuleBacktester:
    def __init__(self, provider, scanner, base_dir, strategy_hash=""):
        self.provider = provider
        self.scanner = scanner
        self.base_dir = base_dir
        # 调用方传入当前策略指纹时，只有 hash 一致且已覆盖目标日期的分析归档
        # 才可直接复用；否则忽略缓存重新扫描，避免混入旧策略口径的结果。
        self.strategy_hash = str(strategy_hash or "")

    def _archive_valid(self, strategy, date_str, meta):
        if not self.strategy_hash:
            return True
        if str(meta.get("strategy_hash") or "") != self.strategy_hash:
            return False
        data_date = str(meta.get("data_date") or "")
        return not data_date or data_date >= str(date_str)

    def _get_signals(self, strategy, date_str):
        records = load_day(self.base_dir, strategy.name, date_str)
        real = [r for r in records if isinstance(r, dict) and r.get("code")]
        if real and self._archive_valid(
                strategy, date_str,
                load_analysis_meta(self.base_dir, strategy.name, date_str)):
            return real
        signals = self.scanner.run(
            target_date=date_str, strategy=strategy, with_realtime=False
        )
        out = []
        for s in signals:
            if isinstance(s, dict):
                out.append(s)
            else:
                out.append({"code": s.code, "name": s.name, "date": s.date,
                            "tag": s.tag, "market": s.market})
        return out

    def run(self, strategy, start, end, capital, fee_config, flags,
            progress_callback=None, log_callback=None, cancel_event=None):
        cur = _parse_date(start)
        ed = _parse_date(end)
        rng = random.Random(0)
        result = RuleBacktestResult(
            strategy_name=strategy.name, start=start, end=end, capital=capital
        )
        equity = capital
        dates = []
        while cur <= ed:
            if is_trade_day(cur):
                dates.append(cur.strftime("%Y%m%d"))
            cur += timedelta(days=1)

        for i, date_str in enumerate(dates):
            if cancel_event is not None and cancel_event.is_set():
                result.cancelled = True
                break
            signals = self._get_signals(strategy, date_str)
            if not signals:
                continue
            # 回测不能只取“最近 800 根”：当回测起点早于本地最近约 3 年时，
            # 信号日会落在窗口之外并被静默跳过。max_bars=0 表示读取该股全部
            # 日线；后续按日期定位，仍不会把信号日之后的数据用于排名。
            kline_by_code = {
                s["code"]: self.provider.get_kline(s["code"], 0, adjust="qfq")
                for s in signals
            }
            ranked = rank_signals(signals, kline_by_code, rng)
            for row in ranked:
                if cancel_event is not None and cancel_event.is_set():
                    result.cancelled = True
                    break
                sig = row["signal"]
                df = kline_by_code.get(sig["code"])
                trade = simulate_trade(
                    df, row, equity, fee_config,
                    flags.get("skip_limit_up", True),
                    flags.get("limit_down_next_open", True),
                    flags.get("skip_suspension", True),
                )
                if trade is None:
                    continue
                result.trades.append(trade)
                equity *= (1.0 + trade.net_return_pct / 100.0)
                result.equity_curve.append((trade.sell_date, round(equity, 2)))
                break
            if result.cancelled:
                break
            if progress_callback:
                progress_callback(i + 1, len(dates), date_str)
        result.summary = build_summary(result)
        result.verdict = build_verdict(result, {
            "min_samples": 20, "target_avg_return_pct": 2.0,
            "max_consecutive_losses": 5,
        })
        return result


def _parse_date(date_str):
    return datetime.strptime(date_str, "%Y%m%d")


def build_summary(result):
    trades = result.trades
    if not trades:
        return {"total": 0, "wins": 0, "losses": 0, "win_rate": None,
                "avg_return_pct": None, "total_return_pct": 0.0,
                "max_drawdown_pct": 0.0, "max_consecutive_losses": 0,
                "cancelled": bool(getattr(result, "cancelled", False))}
    wins = sum(1 for t in trades if (t.net_return_pct or 0) > 0)
    losses = sum(1 for t in trades if (t.net_return_pct or 0) <= 0)
    avg = sum(t.net_return_pct for t in trades) / len(trades)
    max_dd, peak = 0.0, result.equity_curve[0][1]
    for _, equity in result.equity_curve:
        peak = max(peak, equity)
        dd = (equity / peak - 1.0) * 100.0
        max_dd = min(max_dd, dd)
    max_consecutive = current = 0
    for t in trades:
        if (t.net_return_pct or 0) <= 0:
            current += 1
            max_consecutive = max(max_consecutive, current)
        else:
            current = 0
    return {
        "total": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(trades), 4),
        "avg_return_pct": round(avg, 4),
        "total_return_pct": round(
            (result.equity_curve[-1][1] / result.capital - 1.0) * 100.0, 4),
        "max_drawdown_pct": round(max_dd, 4),
        "max_consecutive_losses": max_consecutive,
        "cancelled": bool(getattr(result, "cancelled", False)),
    }


def build_verdict(result, thresholds):
    if getattr(result, "cancelled", False):
        return {"passed": False, "thresholds": dict(thresholds),
                "incomplete": True}
    s = result.summary
    passed = (
        s["total"] >= thresholds["min_samples"]
        and s["avg_return_pct"] is not None
        and s["avg_return_pct"] >= thresholds["target_avg_return_pct"]
        and s["max_consecutive_losses"] < thresholds["max_consecutive_losses"]
    )
    return {"passed": bool(passed), "thresholds": dict(thresholds)}
