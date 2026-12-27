# -*- coding: utf-8 -*-
"""上影冲高反弹 V5 打分器。
基于 20 个通用特征做分段评分，模块化权重。
后续 Phase 2 接入画像系统后可覆盖 default_profile()。"""
from .base import BaseScorer, score_feature

# 模块 → 特征键映射
_MODULES = {
    "量能结构": ["vol_ratio_5d", "vol_ratio_10d", "vol_contraction"],
    "趋势位置": ["ma_ratio_55d", "price_position_10d", "return_10d"],
    "K线形态": ["body_ratio_avg", "up_days_ratio", "doji_count_10d"],
    "稳定性": ["volatility_10d", "max_dd_10d", "gap_count_10d"],
}

# 各特征 golden 区间 + 权重 + 偏离惩罚
# 格式: {feature: (golden_low, golden_high, weight, penalty_low, penalty_high)}
_CONFIG = {
    "vol_ratio_5d":       (0.8, 2.0, 12, 3.0, 1.5),
    "vol_ratio_10d":      (0.7, 2.5, 10, 3.0, 1.5),
    "vol_contraction":    (0.4, 0.9, 12, 2.0, 1.0),
    "ma_ratio_55d":       (0.95, 1.15, 10, 2.0, 2.0),
    "price_position_10d": (0.3, 0.8, 8, 2.0, 2.0),
    "return_10d":          (-5.0, 15.0, 6, 1.0, 2.0),
    "body_ratio_avg":      (0.3, 0.7, 8, 1.0, 1.0),
    "up_days_ratio":       (0.4, 0.8, 8, 1.5, 1.5),
    "doji_count_10d":      (0, 3, 4, 1.0, 2.0),
    "volatility_10d":      (1.0, 4.0, 8, 2.0, 2.0),
    "max_dd_10d":          (-8.0, -1.0, 8, 1.5, 2.0),
    "gap_count_10d":       (0, 2, 6, 1.0, 3.0),
}


class UpperShadowV5Scorer(BaseScorer):
    """上影冲高反弹 V5 打分器。
    基于 20 通用特征，分 4 个模块评分，加权合成总分。"""
    name = "上影冲高V5"

    def score(self, features: dict) -> dict:
        if not features:
            return {"total": 0, "modules": {}, "details": []}
        modules = {}
        details = []
        for mod_name, keys in _MODULES.items():
            ms = 0
            for key in keys:
                if key not in features or key not in _CONFIG:
                    continue
                val = features[key]
                gl, gh, w, pl, ph = _CONFIG[key]
                s = score_feature(val, gl, gh, w, pl, ph)
                ms += s
                details.append({"key": key, "value": val, "score": s, "max": w})
            modules[mod_name] = ms
        total = min(100, sum(modules.values()))
        return {"total": total, "modules": modules, "details": details}
