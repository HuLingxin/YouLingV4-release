# -*- coding: utf-8 -*-
"""策略抽象基类。每个策略继承此类，实现三个核心方法。

三层架构 —— 同一策略覆盖所有场景:

  场景            | prefilter | evaluate | confirm
  ────────────────┼───────────┼──────────┼────────
  历史回测         |    L1     |    L2    |   -
  盘后预筛选       |    L1     |    L2    |   -
  盘中实时选股     |    跳过    |    L2    |   -
  盘中推送确认     |    跳过    |    L2    |   L3

params 字典用于 UI 自动生成参数调节器，格式:
  {"key": {"value": 默认值, "min": 最小, "max": 最大, "step": 步长, "label": "中文名"}}

scenes 列表标注策略适用的场景: ["backtest", "post_market", "intraday", "push"]
"""
from abc import ABC, abstractmethod
from typing import Optional, ClassVar, TYPE_CHECKING
import pandas as pd
from .stock import Signal

if TYPE_CHECKING:
    from engine.scorers.base import BaseScorer


class Strategy(ABC):
    """策略基类。

    子类必须实现:
      prefilter(df) -> bool              L1 全市场粗筛
      evaluate(code, df, target_date)    L2 日级别精细评估
      confirm(df) -> bool                L3 实时止跌确认（可选）
    """
    name: str = "未命名策略"

    # 可调参数（UI 自动渲染）
    params: ClassVar[dict] = {}

    # 打分器（策略专属，由 StrategyManager 注入）
    scorer: "BaseScorer" = None

    # 适用场景
    scenes: ClassVar[list] = ["backtest", "post_market", "intraday", "push"]

    @abstractmethod
    def prefilter(self, df: pd.DataFrame) -> bool:
        """L1 粗筛：df 为近 200 根日线。返回 True 表示值得进一步评估。"""
        ...

    @abstractmethod
    def evaluate(self, code: str, df: pd.DataFrame, target_date: str, check_bottom: bool = True) -> Optional[Signal]:
        """L2 精细评估。

        code 为股票代码。df 为完整历史数据，含 target_date 及之前。
        以 target_date 当天为基准向前看，判断是否符合买入条件。
        返回 Signal 表示入选，None 表示淘汰。
        """
        ...

    def confirm(self, df: pd.DataFrame) -> bool:
        """L3 实时确认：盘中用实时行情二次验证。默认不检查。"""
        return True

    def a_days(self, df: pd.DataFrame, code: str = "") -> list:
        """返回近期 A 日（信号日）日期列表，用于构建「A 日观察名单」。

        子类可覆写：df 为最新日线窗口，code 为股票代码。
        默认返回空列表，表示该策略不提供 A 日明细。
        """
        return []

    def a_day_window(self):
        """返回 A 日→P 日距离窗口 (最短天数, 最长天数+1)；用于过期过滤。

        默认返回 None，表示不按 A 日距离过滤。
        """
        return None

    @classmethod
    def validate_methods(cls) -> list:
        """验证必要方法是否已实现，返回缺失项列表。"""
        missing = []
        for method_name in ["prefilter", "evaluate"]:
            method = getattr(cls, method_name, None)
            if method is None or getattr(method, "__isabstractmethod__", False):
                missing.append(method_name)
        return missing
