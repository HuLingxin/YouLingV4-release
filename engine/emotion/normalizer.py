# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""因子标准化：扩张窗口 Winsorize + 滚动分位（RollingPercentile）。

两条铁律（见 docs/plan-emotion-index.md §4.4）：
  1. 只允许使用 t 及之前的数据——禁止 center=True，禁止任何 shift(-n) 式前视；
  2. 样本不足时输出 NaN，不填 0、不填 50（缺失必须显式可见）。
本模块是纯函数、零 IO、零 Qt 依赖，便于单测与回放。
"""

import numpy as np
import pandas as pd

from . import config


def winsorize_expanding(values, lower=None, upper=None, min_samples=None):
    """扩张窗口 Winsorize：用「截至 t」的样本分位裁剪极值。

    为什么用扩张窗口而不是窗口内裁剪：窗口内裁剪每点要 O(window)，
    扩张窗口只需一次 O(n) 累积分位，成本低一个量级，且同样只用历史数据。

    样本数不足 min_samples 时原样返回——早期样本本来就进不了分位（min_periods 会挡），
    这里不做裁剪反而是更保守的选择（不制造人造极值）。
    """
    lower = config.WINSOR_LOWER if lower is None else lower
    upper = config.WINSOR_UPPER if upper is None else upper
    min_samples = config.MIN_PERIODS if min_samples is None else min_samples

    s = pd.Series(values, dtype="float64")
    if s.empty:
        return s

    count = s.notna().cumsum()
    lo = s.expanding(min_periods=1).quantile(lower)
    hi = s.expanding(min_periods=1).quantile(upper)
    clipped = s.clip(lower=lo, upper=hi)
    # 样本不足：保持原值（避免小样本下 clip 把序列压成一条线）
    return clipped.where(count >= min_samples, s)


def rolling_percentile(values, window=None, min_periods=None):
    """滚动分位（0~100）：当前值在「含自身、长度 window」窗口中的百分位。

    并列值给半权（count(<x) + 0.5*count(==x)），避免大量同分时结果在 0/100 之间跳变。
    t 位置本身为 NaN 时输出 NaN（不参与、也不被计入）。
    """
    window = config.WINDOW_DAYS if window is None else window
    min_periods = config.MIN_PERIODS if min_periods is None else min_periods

    s = pd.Series(values, dtype="float64")
    if s.empty:
        return s

    def _pct(arr):
        if np.isnan(arr[-1]):
            return np.nan
        valid = arr[~np.isnan(arr)]
        n = valid.size
        if n == 0:
            return np.nan
        x = arr[-1]
        lt = np.count_nonzero(valid < x)
        eq = np.count_nonzero(valid == x)
        return (lt + 0.5 * eq) / n * 100.0

    return s.rolling(window, min_periods=min_periods).apply(_pct, raw=True)


def normalize(values, window=None, min_periods=None, lower=None, upper=None):
    """Winsorize + 滚动分位的组合入口（顺序固定，勿调换）。"""
    clipped = winsorize_expanding(values, lower=lower, upper=upper,
                                  min_samples=min_periods)
    return rolling_percentile(clipped, window=window, min_periods=min_periods)