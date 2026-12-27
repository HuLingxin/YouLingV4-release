# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 纯新增：不修改任何既有文件（engine/fear_greed.py 等零改动）
#  · 一期未接入 UI / 推送 / 调度 / 数据维护；删除 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""情绪等级 / 趋势 / 加速度 / 周期 / 背离。

全部是纯函数（无 IO、无状态），阈值集中在 config.py（见 docs/plan-emotion-index.md §4.6）。

一期降级口径（重要）：Limit 因子为 NaN 时，凡「缺了 Limit 就可能改变结论」的判定，
一律按不满足处理，并把 reliable 置 False —— 宁可不出周期，也不要用半残条件报出假周期。
"""

import numpy as np

from . import config


def _num(value):
    """None / NaN → None；其余转 float。"""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) else v


def classify_level(score):
    """0~100 → 7 档等级；score 缺失返回 None。"""
    v = _num(score)
    if v is None:
        return None
    for lo, hi, label in config.LEVEL_BANDS:
        if lo <= v < hi:
            return label
    return config.LEVEL_BANDS[-1][2] if v >= config.LEVEL_BANDS[-1][1] else None


def calc_trend(delta_3d):
    """按 delta_3d 判定趋势；缺失返回 None。"""
    v = _num(delta_3d)
    if v is None:
        return None
    if v >= config.TREND_STRONG_UP:
        return "强势上升"
    if v >= config.TREND_UP:
        return "上升"
    if v > config.TREND_DOWN:
        return "横盘"
    if v > config.TREND_STRONG_DOWN:
        return "下降"
    return "快速下降"


def calc_acceleration(delta_3d, prev_delta_3d):
    """加速度 = delta_3d[t] - delta_3d[t-1]；任一缺失返回 None。"""
    a, b = _num(delta_3d), _num(prev_delta_3d)
    if a is None or b is None:
        return None
    return round(a - b, 4)


def detect_cycle(*, score, delta_3d, prev_score, breadth_score, limit_score,
                 break_rate, prev_break_rate,
                 prev_breadth_score=None, prev_limit_score=None):
    """判定情绪周期。

    返回 (cycle, reliable)：
      reliable=False 表示「缺失的 Limit 因子有可能改变本次结论」——
      例如 score 已满足冰点门槛但 Limit 未知，此时不能断言不是冰点。
    判定顺序：冰点 → 修复 → 发酵 → 高潮 → 退潮 → 正常。
    退潮需要「前一日 score 高位 + 快速回落 + Limit/Breadth 同步下降 + BreakRate 上升」，
    故必须传入前一日的分量（prev_limit_score / prev_breadth_score / prev_break_rate）。
    """
    s = _num(score)
    d3 = _num(delta_3d)
    prev = _num(prev_score)
    breadth = _num(breadth_score)
    limit = _num(limit_score)
    br = _num(break_rate)
    prev_br = _num(prev_break_rate)
    prev_breadth = _num(prev_breadth_score)
    prev_limit = _num(prev_limit_score)

    if s is None:
        return "正常", False

    # 冰点：score 与 Breadth 都已够低，只差 Limit 定夺
    if breadth is not None and s <= config.CYCLE_ICE_SCORE and breadth <= config.CYCLE_ICE_BREADTH:
        if limit is None:
            return "正常", False          # 缺 Limit：可能真是冰点，不下结论
        if limit <= config.CYCLE_ICE_LIMIT:
            return "冰点", True

    # 修复：只看 score 与 delta_3d，不需要 Limit
    if d3 is not None and s <= config.CYCLE_REPAIR_SCORE and d3 >= config.CYCLE_REPAIR_DELTA3:
        return "修复", True

    # 发酵：中位区间且情绪在升温
    if d3 is not None and config.CYCLE_FERMENT_LO < s <= config.CYCLE_FERMENT_HI and d3 > 0:
        return "发酵", True

    # 高潮：score 与 Breadth 都已够高，只差 Limit 定夺
    if breadth is not None and s >= config.CYCLE_CLIMAX_SCORE and breadth >= config.CYCLE_CLIMAX_BREADTH:
        if limit is None:
            return "正常", False          # 缺 Limit：可能真是高潮，不下结论
        if limit >= config.CYCLE_CLIMAX_LIMIT:
            return "高潮", True

    # 退潮：前一日高位 + 快速回落 + 结构同步转弱
    if prev is not None and d3 is not None and prev >= config.CYCLE_EBBS_PREV_SCORE \
            and d3 <= config.CYCLE_EBBS_DELTA3:
        if None in (limit, breadth, br, prev_br, prev_breadth, prev_limit):
            return "正常", False          # 缺结构项：无法确认退潮
        if limit < prev_limit and breadth < prev_breadth and br >= prev_br:
            return "退潮", True

    return "正常", True


def detect_divergence(index_change_pct, score_change):
    """指数与情绪的客观背离类型；不做任何主观解读。

    指数涨跌用百分数（%），score 用分数差。两侧都要越过 config 里的门槛才算背离。
    """
    idx = _num(index_change_pct)
    chg = _num(score_change)
    if idx is None or chg is None:
        return "NONE"
    if idx >= config.DIVERGENCE_INDEX_THRESHOLD and chg <= -config.DIVERGENCE_SCORE_THRESHOLD:
        return "INDEX_UP_EMOTION_DOWN"
    if idx <= -config.DIVERGENCE_INDEX_THRESHOLD and chg >= config.DIVERGENCE_SCORE_THRESHOLD:
        return "INDEX_DOWN_EMOTION_UP"
    return "NONE"