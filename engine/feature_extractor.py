# -*- coding: utf-8 -*-
"""通用特征提取——纯 Python，零 Qt 依赖。
从 V3.2 移植，所有特征只看 signal_date 之前的数据（无未来函数）。"""
import numpy as np

def extract_features(df, signal_date: str, code: str = "") -> dict:
    """提取 20 个通用量化特征。
    df 必须包含: date, open, high, low, close, vol
    signal_date: YYYYMMDD"""
    # 兼容字符串 YYYYMMDD 与 datetime 两种 date 列
    mask = df["date"].astype(str).str.replace("-", "").str[:8] <= signal_date
    if mask.sum() == 0:
        return {}
    sub = df[mask].copy()
    f = {}

    # -- Volume --------------------------------------------------
    vol_now = sub["vol"].iloc[-1]
    for w in [5, 10, 20]:
        if len(sub) >= w + 1:
            ma = sub["vol"].iloc[-(w+1):-1].mean()
            f[f"vol_ratio_{w}d"] = round(vol_now / ma, 4) if ma > 0 else 1.0
        else:
            f[f"vol_ratio_{w}d"] = 1.0
    n60 = min(60, len(sub))
    f["vol_pct_60d"] = round((sub["vol"].iloc[-n60:] < vol_now).mean(), 4)
    for w in [30, 60]:
        if len(sub) >= w + 1:
            mas = sub["vol"].iloc[-w:].rolling(min_periods=1, window=max(3, w//4)).mean()
            x = np.arange(len(mas))
            slope = np.polyfit(x, mas.values, 1)[0]
            f[f"vol_trend_{w}d"] = round(slope, 6)
        else:
            f[f"vol_trend_{w}d"] = 0.0
    if len(sub) >= 10:
        avg3  = sub["vol"].iloc[-4:-1].mean()
        avg10 = sub["vol"].iloc[-11:-1].mean()
        f["vol_contraction"] = round(avg3 / avg10, 4) if avg10 > 0 else 1.0
    else:
        f["vol_contraction"] = 1.0

    # -- Moving average ratios ----------------------------------
    for w in [55, 125]:
        if len(sub) >= w:
            ma = sub["close"].iloc[-w:].mean()
            f[f"ma_ratio_{w}d"] = round(sub["close"].iloc[-1] / ma, 4) if ma > 0 else 1.0
        else:
            f[f"ma_ratio_{w}d"] = 1.0

    # -- Limit-up count (30-day) --------------------------------
    if code.startswith(("30", "68")):
        limit_threshold = 0.195
    else:
        limit_threshold = 0.095
    limit_up_count = 0
    n30 = min(30, len(sub))
    rets = sub.iloc[-n30:]["close"].pct_change().dropna()
    for ret in rets:
        if ret >= limit_threshold:
            limit_up_count += 1
    f["limit_up_count_30d"] = limit_up_count

    # -- K-line patterns (10-day window) ------------------------
    n = min(10, len(sub))
    recent = sub.iloc[-n:]
    if len(recent) >= 2:
        f["return_10d"] = round((recent["close"].iloc[-1] / recent["close"].iloc[0] - 1) * 100, 2)
    else:
        f["return_10d"] = 0.0
    if len(recent) >= 2:
        peak = recent["high"].cummax()
        dd = (recent["close"] - peak) / peak * 100
        f["max_dd_10d"] = round(dd.min(), 2)
    else:
        f["max_dd_10d"] = 0.0
    chg = recent["close"].diff()
    up_days = (chg > 0).sum()
    f["up_days_ratio"] = round(up_days / len(chg), 4) if len(chg) > 0 else 0.5
    signs = (chg > 0).astype(int).tolist()
    max_up = max_down = cur_up = cur_down = 0
    for s in signs:
        if s == 1:
            cur_up += 1; cur_down = 0
            max_up = max(max_up, cur_up)
        elif s == 0:
            cur_down += 1; cur_up = 0
            max_down = max(max_down, cur_down)
    f["max_consec_up"] = max_up
    f["max_consec_down"] = max_down
    body = abs(recent["close"] - recent["open"])
    rng = recent["high"] - recent["low"]
    ratios = (body / rng).replace([np.inf, -np.inf], np.nan).fillna(0)
    f["body_ratio_avg"] = round(ratios.mean(), 4)
    if len(recent) >= 2:
        gaps = (recent["low"].iloc[1:].values > recent["high"].iloc[:-1].values) | (recent["high"].iloc[1:].values < recent["low"].iloc[:-1].values)
        f["gap_count_10d"] = int(gaps.sum())
    else:
        f["gap_count_10d"] = 0
    lo = recent["low"].min()
    hi = recent["high"].max()
    cl = recent["close"].iloc[-1]
    denom = hi - lo
    f["price_position_10d"] = round((cl - lo) / denom, 4) if denom > 0 else 0.5
    if len(recent) >= 2:
        r2 = recent["close"].pct_change().dropna()
        f["volatility_10d"] = round(r2.std() * 100, 4)
    else:
        f["volatility_10d"] = 0.0
    f["doji_count_10d"] = int((ratios < 0.1).sum())
    return f
