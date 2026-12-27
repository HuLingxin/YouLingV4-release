# -*- coding: utf-8 -*-
"""打分器基类与公共打分函数。每个策略实现自己的 Scorer 子类。"""
import math
from abc import ABC, abstractmethod

def score_feature(val, golden_low, golden_high, weight, penalty_low, penalty_high) -> int:
    """对单个特征打分。

    golden 区间内得满分；区间外按相对偏离比例扣分，扣到 0 为止。
    支持负值区间（如回撤），偏离方向以数值大小为准。
    """
    if not isinstance(val, (int, float)) or not math.isfinite(val):
        return 0
    if golden_low <= val <= golden_high:
        return weight
    if val < golden_low:
        base = abs(golden_low) if golden_low != 0 else 1.0
        dist = (golden_low - val) / base
        return max(0, weight - int(weight * dist * penalty_low))
    base = abs(golden_high) if golden_high != 0 else 1.0
    dist = (val - golden_high) / base
    return max(0, weight - int(weight * dist * penalty_high))

class BaseScorer(ABC):
    """打分器基类。

    子类只需实现 score()，可选覆盖 default_profile()。"""
    name: str = "base"

    @abstractmethod
    def score(self, features: dict) -> dict:
        """根据特征计算评分。

        Args:
            features: extract_features() 返回的特征字典

        Returns:
            {"total": 85.5, "modules": {"模块A": 90, ...}}
            total 范围 0-100"""
        ...

    def default_profile(self) -> dict | None:
        """返回默认画像（标注不足时使用）。None 表示不启用画像打分。"""
        return None
