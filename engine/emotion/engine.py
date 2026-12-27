# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""EmotionEngine —— 贪恐指数 V2 门面：抽取 → 标准化 → 合成 → 派生字段 → 缓存。

对外只有一个类，UI / 推送 / 脚本都只依赖它（见 docs/plan-emotion-index.md §4.1）。
一期不接线：本类被调用时才会读盘算数，没人调用就完全不产生副作用。
"""

import numpy as np
import pandas as pd

from . import config, cycle, extract, normalizer, store


def _round(value, nd=4):
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) else round(v, nd)


class EmotionEngine:
    """贪恐指数 V2。"""

    def __init__(self, provider=None, tdx_path=None, root=None, log=None):
        self.provider = provider
        self.tdx_path = tdx_path
        self.root = root                 # 测试注入：数据根目录（其下建 emotion/）
        self._log = log

    # ── 对外入口 ────────────────────────────────────────────────────────
    def calculate(self, target_date=None, *, universe="all", timeframe="1d",
                  use_cache=True) -> dict:
        """按已落盘的序列算出某日 snapshot（默认最新一日）。

        读的是 store.series.jsonl（回放产物），自身不做全市场遍历 ——
        这样界面刷新不会触发几分钟的全量计算。
        """
        rows = store.load_series(self.root)
        if not rows:
            return {"error": "no_series",
                    "hint": "先调用 EmotionEngine.build_history() 产出序列"}
        snaps = self._snapshots(rows, universe=universe, timeframe=timeframe)
        if not snaps:
            return {"error": "no_snapshot"}
        date = str(target_date) if target_date else snaps[-1]["date"]
        snap = next((s for s in snaps if s["date"] == date), None)
        if snap is None:
            return {"error": "date_not_found", "date": date,
                    "available": [s["date"] for s in snaps[-5:]]}
        if use_cache:
            key = store.cache_key(date, universe, timeframe, snap.get("fingerprint", ""))
            cached = store.load_cache(self.root).get(key)
            if cached:
                return cached
            store.save_cache(key, snap, self.root)
        return snap

    def get_snapshot(self, target_date=None) -> dict:
        """取 snapshot（等价于 calculate 的语义化别名）。"""
        return self.calculate(target_date)

    def latest_cached(self):
        """读最近一次落盘的 snapshot（不计算），供启动时展示用。"""
        return store.load_latest(self.root)

    def build_history(self, *, start=None, end=None, bars=None, force=False,
                      progress_cb=None, heartbeat=None) -> dict:
        """回放：全市场抽取 + 标准化 + 合成，逐日写回 series.jsonl 与 latest.json。"""
        if self.provider is None:
            return {"error": "no_provider"}
        say = self._log or (lambda _m: None)
        res = extract.extract_series(
            self.provider, self.tdx_path, bars=bars, force=force,
            progress_cb=progress_cb, heartbeat=heartbeat, log=say, root=self.root)
        rows = store.load_series(self.root)
        if start or end:
            rows = [r for r in rows
                    if (not start or str(r.get("date")) >= str(start))
                    and (not end or str(r.get("date")) <= str(end))]
        if not rows:
            return {"error": "no_series"}

        snaps = self._snapshots(rows)
        store.append_series([_series_row(s) for s in snaps], self.root)
        store.save_latest(snaps[-1], self.root)
        say(f"[贪恐V2] 回放完成：{len(snaps)} 天，最新 {snaps[-1]['date']} "
            f"score={snaps[-1]['score']} level={snaps[-1]['level']}")
        return {"dates": len(snaps), "last": snaps[-1],
                "universe": res.get("universe"), "written": res.get("written")}

    # ── 核心：序列 → 逐日快照 ───────────────────────────────────────────
    def _snapshots(self, rows, *, universe="all", timeframe="1d") -> list:
        rows = sorted(rows, key=lambda r: str(r.get("date", "")))
        if not rows:
            return []
        idx = [str(r.get("date")) for r in rows]
        fingerprint = store.source_fingerprint()

        # 1) 各因子原始量 → 0~100 分位（复合因子先算子项分位再加权，见 _composite_score）
        scores = {}
        for factor in config.CORE_FACTORS:
            composite = config.COMPOSITE_FACTORS.get(factor)
            if composite:
                scores[factor] = _composite_score(rows, idx, composite)
                continue
            vals = pd.Series([_raw(rows[i], factor) for i in range(len(rows))],
                             index=idx, dtype="float64")
            s = normalizer.normalize(vals)
            if factor in config.INVERT_FACTORS:
                s = 100.0 - s
            scores[factor] = s

        # 1b) 短线情绪（二期）：与总分**分离** —— 只输出 items 与独立 score，不并入 final
        st_items, st_score = _short_term(rows, idx)

        # 2) 加权合成：只对有效因子归一化权重。
        #    注意：必须用「掩码求和」而不是逐项相加 —— 整列缺失的因子相加时会把 NaN
        #    传播给整个加权和，把总分算成缺失。一期是 limit / risk_appetite 整列缺，
        #    三期起两者都可算，但 risk_appetite 在指数文件缺失时仍会整列缺（属正常）。
        factors = list(config.CORE_FACTORS)
        mat = np.vstack([scores[f].to_numpy(dtype="float64") for f in factors])
        wts = np.array([config.FACTOR_WEIGHTS[f] for f in factors],
                       dtype="float64").reshape(-1, 1)
        valid = ~np.isnan(mat)
        wsum = (valid * wts).sum(axis=0)
        total = np.nansum(np.where(valid, mat * wts, 0.0), axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            raw_total = pd.Series(np.where(wsum > 0, total / wsum, np.nan),
                                  index=idx, dtype="float64")

        # 3) EMA 平滑（span=3）：只在有值的样本上递推，缺失保持缺失
        final = pd.Series(np.nan, index=idx, dtype="float64")
        mask = raw_total.notna()
        if mask.any():
            final[mask] = raw_total[mask].ewm(span=config.EMA_SPAN, adjust=False).mean()

        # 4) 派生字段
        delta = {n: final - final.shift(n) for n in (1, 3, 5)}
        prev_delta3 = delta[3].shift(1)      # 供加速度使用（acceleration = d3[t] - d3[t-1]）
        snaps = []
        for i, day in enumerate(idx):
            row = rows[i]
            meta = dict(row.get("meta") or {})
            raw = dict(row.get("raw") or {})
            breadth_score = _val(scores["breadth"].iloc[i])
            limit_score = _val(scores["limit"].iloc[i])
            p_breadth = _val(scores["breadth"].iloc[i - 1]) if i >= 1 else None
            p_limit = _val(scores["limit"].iloc[i - 1]) if i >= 1 else None
            cyc, cyc_ok = cycle.detect_cycle(
                score=_val(final.iloc[i]),
                delta_3d=_val(delta[3].iloc[i]),
                prev_score=_val(final.iloc[i - 1]) if i >= 1 else None,
                breadth_score=breadth_score,
                limit_score=limit_score,
                break_rate=raw.get("break_rate"),
                prev_break_rate=(rows[i - 1].get("raw") or {}).get("break_rate") if i >= 1 else None,
                prev_breadth_score=p_breadth,
                prev_limit_score=p_limit,
            )
            # 三期起 CORE_FACTORS 8 个全部可算 → confidence 上限 1.0；
            # 指数文件未下载时 risk_appetite（以及同源的 volatility）会缺，confidence 随之下调，
            # 这是刻意的可见性：缺数据必须在置信度上体现，不能靠填 0 掩盖。
            confidence = sum(1 for f in config.CORE_FACTORS
                             if _val(scores[f].iloc[i]) is not None) / len(config.CORE_FACTORS)
            snaps.append({
                "date": day,
                "universe": universe,
                "timeframe": timeframe,
                "module": config.MODULE_TAG,
                "score": _round(final.iloc[i], 2),
                # 平滑前的加权分：供分布报告对照两套平滑口径，也便于回滚期核对
                "score_raw": _round(raw_total.iloc[i], 2),
                "level": cycle.classify_level(_val(final.iloc[i])),
                "trend": cycle.calc_trend(_val(delta[3].iloc[i])),
                "cycle": cyc,
                "cycle_reliable": cyc_ok,
                "divergence": cycle.detect_divergence(raw.get("index_pct"),
                                                      _val(delta[1].iloc[i])),
                "delta_1d": _round(delta[1].iloc[i], 2),
                "delta_3d": _round(delta[3].iloc[i], 2),
                "delta_5d": _round(delta[5].iloc[i], 2),
                "acceleration": cycle.calc_acceleration(_val(delta[3].iloc[i]),
                                                        _val(prev_delta3.iloc[i])),
                "confidence": round(confidence, 4),
                "features": {f: _round(scores[f].iloc[i], 2) for f in config.CORE_FACTORS},
                "raw": raw,
                "short_term": _short_term_snapshot(st_items, st_score, i),
                "meta": {
                    "active_count": meta.get("active_count"),
                    "unreliable": not bool(row.get("reliable", True)),
                    "unreliable_reasons": meta.get("unreliable_reasons") or [],
                    "xdxr_missing": meta.get("xdxr_missing"),
                    "limit_approx": meta.get("limit_approx"),
                    # 二期：当日因"上市不足 N 个交易日"退出涨跌停统计的股票数
                    "new_listing_excluded": meta.get("new_listing_excluded"),
                    "window_days": config.WINDOW_DAYS,
                    "min_periods": config.MIN_PERIODS,
                },
                "fingerprint": fingerprint,
            })
        return snaps


def _raw(row, factor):
    """取某个因子的原始量（None / 缺键 → NaN）。

    因子名与原始量键名可能不同（见 config.RAW_KEYS），不能直接用因子名当键。
    """
    return _raw_by_key(row, config.RAW_KEYS.get(factor, factor))


def _raw_by_key(row, key):
    """按 raw 键取原始量（None / 缺键 → NaN）。二期复合因子与短线情绪都按 raw 键取数。"""
    v = (row.get("raw") or {}).get(key)
    if v is None:
        return np.nan
    try:
        return float(v)
    except (TypeError, ValueError):
        return np.nan


def _weighted_score(mat, weights, index):
    """按权重合成（NaN 掩码 + 权重重新归一化）。

    与主合成同一口径：**不能逐项相加**，否则某个子项整列缺失会把结果算成 NaN。
    缺失子项不参与，其权重按比例让给其余子项。
    """
    w = np.asarray(weights, dtype="float64").reshape(-1, 1)
    valid = ~np.isnan(mat)
    wsum = (valid * w).sum(axis=0)
    total = np.nansum(np.where(valid, mat * w, 0.0), axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        return pd.Series(np.where(wsum > 0, total / wsum, np.nan),
                         index=index, dtype="float64")


def _composite_score(rows, idx, parts):
    """复合因子：子项各自标准化后加权（二期 Limit 用；normalizer 保持纯单列）。

    parts: ((raw 键, 子权重, 是否取反), ...)，见 config.COMPOSITE_FACTORS。
    """
    mat, weights = [], []
    for raw_key, weight, invert in parts:
        vals = pd.Series([_raw_by_key(rows[i], raw_key) for i in range(len(rows))],
                         index=idx, dtype="float64")
        s = normalizer.normalize(vals)
        if invert:
            s = 100.0 - s          # 取反后仍是 0~100 分位（缺失保持缺失）
        mat.append(s.to_numpy(dtype="float64"))
        weights.append(float(weight))
    if not mat:
        return pd.Series(np.nan, index=idx, dtype="float64")
    return _weighted_score(np.vstack(mat), weights, idx)


def _short_term(rows, idx):
    """短线情绪（二期）：7 个子项各自标准化的 0~100 分位 + 独立加权分。

    返回 (items, score)：items 是 {子项名: Series}，score 是加权合成（不并入总分）。
    子项权重、raw 键映射、取反项都集中在 config（SHORT_TERM_*）。
    """
    items = {}
    for name, raw_key in config.SHORT_TERM_RAW_KEYS.items():
        vals = pd.Series([_raw_by_key(rows[i], raw_key) for i in range(len(rows))],
                         index=idx, dtype="float64")
        s = normalizer.normalize(vals)
        if name in config.SHORT_TERM_INVERT:
            s = 100.0 - s
        items[name] = s
    if not items:
        return {}, pd.Series(np.nan, index=idx, dtype="float64")
    order = [n for n in config.SHORT_TERM_RAW_KEYS if n in items]
    mat = np.vstack([items[n].to_numpy(dtype="float64") for n in order])
    weights = [float(config.SHORT_TERM_WEIGHTS.get(n, 0.0)) for n in order]
    return items, _weighted_score(mat, weights, idx)


def _short_term_snapshot(items, score, i):
    """第 i 天的短线情绪字段；整体缺失返回 None（不填 0，保持“缺失可见”）。"""
    val = _val(score.iloc[i]) if hasattr(score, "iloc") else None
    if val is None:
        return None
    return {
        "score": _round(val, 2),
        "items": {k: _round(_val(v.iloc[i]), 2) for k, v in items.items()},
    }


def _val(value):
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) else v


def _series_row(snap) -> dict:
    """snapshot → series.jsonl 的一行（保留 raw/meta，便于下一步重算）。"""
    return {
        "date": snap["date"],
        "score": snap["score"],
        "score_raw": snap.get("score_raw"),
        "level": snap["level"],
        "trend": snap["trend"],
        "cycle": snap["cycle"],
        "cycle_reliable": snap["cycle_reliable"],
        "divergence": snap["divergence"],
        "delta_1d": snap["delta_1d"],
        "delta_3d": snap["delta_3d"],
        "delta_5d": snap["delta_5d"],
        "acceleration": snap["acceleration"],
        "confidence": snap["confidence"],
        "features": snap["features"],
        "short_term": snap.get("short_term"),
        "raw": snap["raw"],
        "meta": snap["meta"],
        "fingerprint": snap["fingerprint"],
    }