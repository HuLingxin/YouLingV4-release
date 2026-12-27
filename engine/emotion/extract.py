# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""全市场抽取：把本地日线折算成「逐日因子快照」并落盘。

性能口径（docs/plan-emotion-index.md §4.9）：**全市场只读一次**，一次遍历算出区间内
每一天的因子；本机实测 5154 只 × 800 根 ≈ 4.6 秒（≈0.89 ms/只）。

一期硬约束：**全程零联网**。复权因子只读本地 market_data/xdxr/*.json，
不调用 data/adjuster.py（它缓存过期会联网下载）。
"""

import json
import os

import numpy as np
import pandas as pd

from . import config, store
from .features import EmotionFeatureEngine


# ── 股票池 ──────────────────────────────────────────────────────────────────
def load_universe(provider, prefixes=None) -> list:
    """取 A 股代码列表（复用 provider 自己的口径，不额外加过滤）。"""
    try:
        raw = provider.get_stock_list(prefixes) if prefixes else provider.get_stock_list()
    except Exception:
        return []
    codes = []
    for item in raw or []:
        code = item[0] if isinstance(item, (tuple, list)) else item
        code = str(code).strip()
        if code:
            codes.append(code)
    # 去重且保序，避免同一只被算两次（重复累加会翻倍涨跌家数）
    seen, out = set(), []
    for c in codes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


# ── 日线 ────────────────────────────────────────────────────────────────────
def load_bars(provider, codes, bars=None, *, progress_cb=None, heartbeat=None) -> dict:
    """顺序读取全市场日线（本地文件读，参考 ui/turnover_worker.py 的同款做法）。

    读不到的跳过（不填、不猜）：停牌/退市/文件缺失都会自然消失。
    """
    bars = int(bars or config.DEFAULT_BARS)
    out, total = {}, len(codes)
    for i, code in enumerate(codes):
        if heartbeat is not None and i % 500 == 0:
            heartbeat()
        if progress_cb is not None and i % 200 == 0:
            progress_cb(i, total)
        try:
            df = provider.get_kline(code, bars)
        except Exception:
            df = None
        if df is None or len(df) < 2:
            continue
        out[code] = df
    if progress_cb is not None:
        progress_cb(total, total)
    return out


# ── 复权因子（只读本地缓存）─────────────────────────────────────────────────
def load_xdxr(tdx_path, codes, *, progress_cb=None, heartbeat=None) -> dict:
    """读取本地除权因子缓存 market_data/xdxr/{code}.json。

    返回 {code: factors}。**文件缺失的 code 不会出现在结果里** —— 调用方据此把该股
    当日排除出 HighLow（见 §4.3），而不是当成「无除权」硬算。
    """
    base = os.path.join(str(tdx_path), "xdxr")
    out, total = {}, len(codes)
    for i, code in enumerate(codes):
        if heartbeat is not None and i % 1000 == 0:
            heartbeat()
        if progress_cb is not None and i % 500 == 0:
            progress_cb(i, total)
        path = os.path.join(base, f"{code}.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
            factors = payload.get("factors")
            if isinstance(factors, list):
                out[code] = factors
        except Exception:
            continue
    return out


# ── 名称表（只读本地缓存，绝不联网）─────────────────────────────────────────
def load_name_map(provider) -> dict:
    """读取本地名称表 {code: 名称}，用于 ST 判定（主板 ST 涨跌幅是 5%）。

    只调 provider.get_stock_name_map()（本地/内存缓存，见 skill 里“名称表两层”口径），
    **绝不触发 refresh_stock_names()**；拿不到就返回空 dict → 一律按非 ST 处理。
    """
    try:
        names = provider.get_stock_name_map()
    except Exception:
        return {}
    return {str(k): str(v) for k, v in (names or {}).items() if k}


# ── 交易日轴 ────────────────────────────────────────────────────────────────
def build_dates(bars_by_code, min_active=None) -> list:
    """由「实测有数据的日期」构造交易日轴（与仓库休市日交叉验证同一口径）。

    这里用的是「日历下限」MIN_DATES_ACTIVE：低到明显不是完整交易日的日子（半天数据、
    目录残缺）直接不产出行；而「股票数偏少但仍算交易日」的情况交给 reliability 标注，
    两者是两个概念，不要混用同一个阈值（见 config 注释）。
    """
    min_active = config.MIN_DATES_ACTIVE if min_active is None else int(min_active)
    chunks = []
    for df in bars_by_code.values():
        if df is None or len(df) == 0:
            continue
        try:
            chunks.append(df["date"].astype(str).to_numpy(dtype="<U8"))
        except Exception:
            continue
    if not chunks:
        return []
    all_dates = np.concatenate(chunks)
    uniq, counts = np.unique(all_dates, return_counts=True)
    keep = uniq[counts >= min_active]
    return [str(d) for d in keep]


# ── 指数 ────────────────────────────────────────────────────────────────────
def _index_providers(provider) -> list:
    """指数取数候选（按优先级）：provider → provider._local → 各 fallback provider。

    **为什么必须有 _local**：PyTdx / Mootdx / MiniQmt 这些联网 provider 自己没实现
    get_index_kline（指数由本地 TdxProvider 读 .day），老实现会退到 get_kline(code) ——
    而 "000001" 在股票表里是**平安银行**、"000852" 也会被当普通股票读，于是波动率与
    风险偏好算在了另一个标的上（实测 PyTdx 下 000001 取回的是 0.12 的归一化价）。
    同一套走法见 engine/fear_greed.py::_get_index_kline。
    """
    seen, out = set(), []
    queue = [provider] + list(getattr(provider, "_fallback_providers", None) or [])
    while queue:
        item = queue.pop(0)
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        out.append(item)
        local = getattr(item, "_local", None)
        if local is not None and id(local) not in seen:
            queue.append(local)
    return out


def _to_close_series(df):
    """K 线 DataFrame → pd.Series(date -> close)；结构不对返回 None。"""
    try:
        series = pd.Series(
            pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64"),
            index=df["date"].astype(str).to_numpy(dtype="<U8"),
        )
    except Exception:
        return None
    series = series[~series.index.duplicated(keep="last")].sort_index()
    return series if len(series) else None


def load_index_close(provider, code=None, bars=None):
    """取指数收盘序列（默认上证），返回 pd.Series(date -> close)；取不到返回 None。"""
    code = code or config.INDEX_CODE
    bars = int(bars or config.DEFAULT_BARS)
    for candidate in _index_providers(provider):
        getter = getattr(candidate, "get_index_kline", None)
        if not callable(getter):
            continue
        try:
            df = getter(code, bars)
        except Exception:
            df = None
        if df is not None and len(df):
            series = _to_close_series(df)
            if series is not None:
                return series
    # 最后兜底：部分 provider 的指数也在股票列表里（老行为保留，但排在本地指数之后）
    try:
        df = provider.get_kline(code, bars)
    except Exception:
        df = None
    if df is not None and len(df):
        return _to_close_series(df)
    return None


# ── 抽取主流程 ──────────────────────────────────────────────────────────────
def extract_series(provider, tdx_path, *, bars=None, min_active=None, force=False,
                   progress_cb=None, heartbeat=None, log=None, root=None) -> dict:
    """抽取全市场逐日特征并落盘。

    返回 {"dates": [...], "features": {date: payload}, "written": N, "universe": N}。
    series.jsonl 此处只写 raw/meta；score 由 EmotionEngine.build_history() 回填
    （同一天以最后写入为准，见 store.append_series 的去重口径）。

    force=False 时已存在的 features/{date}.json 不再重写，便于增量运行。
    root 为测试/多实例注入的数据根目录（其下建 emotion/；默认 data/）。
    """
    say = log or (lambda _m: None)
    codes = load_universe(provider)
    if not codes:
        say("[贪恐V2] 股票池为空，抽取中止")
        return {"dates": [], "features": {}, "written": 0, "universe": 0}

    say(f"[贪恐V2] 股票池 {len(codes)} 只，开始读取日线（每只 {int(bars or config.DEFAULT_BARS)} 根）")
    bars_map = load_bars(provider, codes, bars, progress_cb=progress_cb, heartbeat=heartbeat)
    if not bars_map:
        say("[贪恐V2] 无可用日线，抽取中止")
        return {"dates": [], "features": {}, "written": 0, "universe": len(codes)}

    dates = build_dates(bars_map)          # 日历下限用 MIN_DATES_ACTIVE
    if not dates:
        say("[贪恐V2] 无满足有效股票数下限的交易日，抽取中止")
        return {"dates": [], "features": {}, "written": 0, "universe": len(bars_map)}

    xdxr = load_xdxr(tdx_path, list(bars_map.keys()), heartbeat=heartbeat)
    names = load_name_map(provider)      # 二期：ST 判定用（只读本地缓存，不联网）
    index_close = load_index_close(provider, bars=bars)
    # 三期：RiskAppetite 需要 大盘(沪深300) / 小盘(中证1000) 两条指数序列。
    # 只读本地 .day（load_index_close 不联网），缺文件就是缺 —— 该因子保持 NaN，
    # 不做任何「顺手补一下」的联网动作（抽取链的零联网约束见本文件开头）。
    index_extra = {}
    for _code in (config.LARGE_CAP_INDEX, config.SMALL_CAP_INDEX):
        _s = load_index_close(provider, _code, bars=bars)
        if _s is not None and len(_s):
            index_extra[_code] = _s
    say(f"[贪恐V2] 交易日 {len(dates)} 天（{dates[0]}~{dates[-1]}），"
        f"复权因子覆盖 {len(xdxr)}/{len(bars_map)}，"
        f"名称表覆盖 {len(names)}/{len(bars_map)}（缺失按非 ST 处理），"
        f"风险偏好指数 {len(index_extra)}/2（{config.LARGE_CAP_INDEX}+{config.SMALL_CAP_INDEX}），"
        f"开始计算")

    engine = EmotionFeatureEngine(log=say)
    raw_by_date = engine.compute_series(
        bars_map, dates, xdxr_by_code=xdxr, index_close=index_close,
        index_extra=index_extra,
        name_by_code=names, progress_cb=progress_cb, heartbeat=heartbeat)

    existing = set() if force else set(
        str(r.get("date")) for r in store.load_series(root))
    rows, written = [], 0
    for day in dates:
        item = raw_by_date.get(day)
        if not item:
            continue
        payload = _payload(day, item, len(bars_map), min_active)
        if day not in existing:
            store.save_features(day, payload, root)
            written += 1
        rows.append({
            "date": day,
            "raw": payload["raw"],
            "meta": payload["meta"],
            "fingerprint": store.source_fingerprint(),
        })
    if rows:
        store.append_series(rows, root)
    say(f"[贪恐V2] 抽取完成：{len(rows)} 天（新写入 {written} 天）")
    return {"dates": dates, "features": raw_by_date, "written": written,
            "universe": len(bars_map)}


def _payload(day, item, universe_size, min_active=None) -> dict:
    """把单日计算结果整理成落盘结构（含 reliability 标注）。"""
    min_active = config.MIN_ACTIVE if min_active is None else int(min_active)
    meta = dict(item.get("meta") or {})
    active = int(meta.get("active_count") or 0)
    xdxr_missing = int(meta.get("xdxr_missing") or 0)
    ratio = (xdxr_missing / active) if active > 0 else 1.0
    reasons = []
    if active < min_active:
        reasons.append("active_below_min")
    if ratio > config.XDXR_MISSING_RATIO:
        reasons.append("xdxr_missing")
    meta.update({"universe_size": int(universe_size),
                 "xdxr_missing_ratio": round(ratio, 4),
                 "unreliable_reasons": reasons})
    return {
        "date": day,
        "universe": "all",
        "timeframe": "1d",
        "module": config.MODULE_TAG,
        "window_days": config.WINDOW_DAYS,
        "min_periods": config.MIN_PERIODS,
        "active_count": active,
        "reliable": not reasons,
        "raw": item.get("raw") or {},
        "meta": meta,
    }
