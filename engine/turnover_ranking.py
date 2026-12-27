# -*- coding: utf-8 -*-
"""成交排行引擎（纯逻辑，不依赖 Qt/网络，便于单测）。

口径（与需求确认一致）：
- 范围：沪深 A 股（60/00/30/68），不含北交所/指数；ST 不剔除。
- 周期 = 滚动窗口：日榜=最近 1 个交易日，周=最近 5 个，月=最近 20 个，年=最近 250 个交易日；
  可选“截止日”，默认最近交易日，窗口 = 截止日及之前的 N 个交易日。
- 成交额(amount) = 窗口内各交易日成交额求和。
- 涨跌幅(pct)   = 窗口内最后一个交易日的单日涨跌幅（收盘对前一交易日收盘）。
- 区间涨跌幅(pct_range) = 窗口首尾累计：截止日收盘 / 窗口首日前一交易日收盘 - 1。
- 行业榜：按成分股成交额聚合，行业涨跌幅按成分股成交额加权。
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional

# 沪深 A 股代码前缀（不含北交所/指数）
CN_PREFIXES = ("60", "00", "30", "68")

# 周期 -> 滚动窗口交易天数
PERIOD_SESSIONS = {"day": 1, "week": 5, "month": 20, "year": 250}


def normalize_code(raw) -> Optional[str]:
    """统一股票代码：'600000.SH'/'sh600000' -> '600000'；非法返回 None。"""
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if s.startswith(("SH", "SZ", "BJ")):
        s = s[2:]
    for sep in (".", "_", "-"):
        if sep in s:
            s = s.split(sep, 1)[0]
    if len(s) == 6 and s.isdigit():
        return s
    return None


def keep_a_share(code: str) -> bool:
    """是否属于排行范围（沪深 A 股，按代码前缀）。"""
    return code.startswith(CN_PREFIXES)


def is_trading_session(now=None) -> bool:
    """是否处于 A 股交易时段（交易日 09:20-15:05）。"""
    try:
        from domain import calendar as cal
        now = now or datetime.now()
        if not cal.is_trade_day(now):
            return False
        hm = now.hour * 100 + now.minute
        return 9 * 100 + 20 <= hm <= 15 * 100 + 5
    except Exception:
        return False


def sessions_up_to(cutoff, n: int) -> List[str]:
    """返回截止日(含)及其之前共 n 个交易日的日期（升序，YYYYMMDD）。

    cutoff 若非交易日（周末/节假日），自动取它之前最近一个交易日作为截止。
    返回不足 n 个时按实际个数返回（历史数据不足时）。
    """
    from domain import calendar as cal

    if isinstance(cutoff, datetime):
        dt = cutoff
    else:
        dt = datetime.strptime(str(cutoff).strip(), "%Y%m%d")
    try:
        if not cal.is_trade_day(dt):
            dt = cal.previous_trade_day(dt)
    except Exception:
        return []
    dates: List[str] = []
    d = dt
    for _ in range(n):
        dates.append(d.strftime("%Y%m%d"))
        d = cal.previous_trade_day(d)
    return list(reversed(dates))


def window_base_date(dates: List[str]) -> str:
    """窗口首日的前一个交易日（区间涨跌幅的基准收盘日）。"""
    from domain import calendar as cal
    if not dates:
        return ""
    first = datetime.strptime(dates[0], "%Y%m%d")
    return cal.previous_trade_day(first).strftime("%Y%m%d")


def window_metrics(code: str, name: str, bars, dates: List[str], base_date: str,
                   rt: Optional[dict] = None):
    """按滚动窗口计算单只股票排行指标。

    bars: 本地日线 DataFrame(升序, date=YYYYMMDD str, 含 close/amount) 或 None
    dates: 窗口内交易日（升序），最后一个即截止日
    base_date: 窗口首日前一交易日（区间涨跌幅基准）
    rt: 仅“日榜 + 盘中实时”时传入 {price, amount}，否则 None（用日线收盘）
    """
    if not dates or bars is None or len(bars) == 0:
        return None
    try:
        dmap = {}
        for _, row in bars.iterrows():
            ds = str(row.get("date", "")).replace("-", "")
            if ds.isdigit():
                dmap[ds] = row

        last_date = dates[-1]
        last_row = dmap.get(last_date)
        live = rt is not None and len(dates) == 1

        base_row = dmap.get(base_date)
        base_close = float(base_row.get("close") or 0) if base_row is not None else 0.0
        if base_close <= 0:
            return None

        if live:
            price = float(rt.get("price") or 0)
            if price <= 0:
                return None
            amount_win = float(rt.get("amount") or 0)
            if amount_win <= 0 and last_row is not None:
                amount_win = float(last_row.get("amount") or 0)
            pct_base_close = base_close  # 日榜单日涨跌 = 相对前一交易日
        else:
            if last_row is None:
                return None
            price = float(last_row.get("close") or 0)
            if price <= 0:
                return None
            amount_win = 0.0
            for d in dates:
                row = dmap.get(d)
                amount_win += float(row.get("amount") or 0) if row is not None else 0.0
            prev_date = dates[-2] if len(dates) >= 2 else base_date
            prev_row = dmap.get(prev_date)
            pct_base_close = float(prev_row.get("close") or 0) if prev_row is not None else 0.0

        if pct_base_close <= 0:
            return None
        return {
            "code": code,
            "name": name,
            "price": price,
            "amount": amount_win,
            "pct": (price / pct_base_close - 1.0) * 100.0,
            "pct_range": (price / base_close - 1.0) * 100.0,
            "date_last": last_date,
        }
    except Exception:
        return None


def rank_rows(rows: List[dict], top_n: int = 10, key: str = "amount") -> List[dict]:
    """按 key 降序取 TopN（金额类；缺数据的自动沉底）。"""
    valid = [r for r in rows if r is not None and r.get(key) is not None]
    valid.sort(key=lambda r: r[key], reverse=True)
    out = []
    for i, r in enumerate(valid[:top_n], start=1):
        item = dict(r)
        item["rank"] = i
        out.append(item)
    return out


def build_industry_summary(rows: List[dict], industry_of: Dict[str, str]) -> List[dict]:
    """按行业聚合：成交额求和 + 按成交额加权涨跌幅。"""
    groups: Dict[str, dict] = {}
    order: List[str] = []
    for r in rows:
        if r is None:
            continue
        ind = industry_of.get(r.get("code") or "", "") or "未分类"
        if ind not in groups:
            groups[ind] = {
                "industry": ind,
                "amount": 0.0,
                "w": 0.0,          # Σ amount*pct（最后交易日单日）
                "wr": 0.0,         # Σ amount*pct_range（区间）
                "count": 0,
            }
            order.append(ind)
        g = groups[ind]
        g["count"] += 1
        g["amount"] += float(r.get("amount") or 0)
        g["w"] += float(r.get("amount") or 0) * float(r.get("pct") or 0)
        g["wr"] += float(r.get("amount") or 0) * float(r.get("pct_range") or 0)
    out = []
    for ind in order:
        g = groups[ind]
        out.append({
            "industry": ind,
            "amount": g["amount"],
            "pct": (g["w"] / g["amount"]) if g["amount"] > 0 else 0.0,
            "pct_range": (g["wr"] / g["amount"]) if g["amount"] > 0 else 0.0,
            "count": g["count"],
        })
    return out


def rank_industry_rows(summaries: List[dict], top_n: int = 10) -> List[dict]:
    """行业按成交额降序取 TopN。"""
    valid = [s for s in summaries if s is not None]
    valid.sort(key=lambda s: s["amount"], reverse=True)
    out = []
    for i, s in enumerate(valid[:top_n], start=1):
        item = dict(s)
        item["rank"] = i
        out.append(item)
    return out