# -*- coding: utf-8 -*-
"""策略骨架模板（随程序发布，供「策略管理 → 新建策略」复制使用）。

**这里没有任何真实选股逻辑**：只是满足软件识别条件的最小实现，
新建策略后请在 prefilter / evaluate 里写自己的判断。

软件扫描 strategies/ 目录时，识别满足以下条件的类：
  1. 继承 domain.strategy.Strategy
  2. 实现了 prefilter(df) -> bool
  3. 实现了 evaluate(code, df, target_date) -> Signal | None
  4. 类名 != "Strategy"

目录结构：
  strategies/策略名/strategy.py    策略逻辑（必须）
  strategies/策略名/scorer.py      打分器（可选）
  strategies/策略名/annotations/   标注数据（程序自动生成）
"""
from typing import Optional

import pandas as pd

from domain.stock import Signal
from domain.strategy import Strategy


class MyStrategy(Strategy):
    """新建策略的骨架：改类名与 name，再实现 prefilter / evaluate。"""

    name = "我的策略"

    # params 会在界面上自动生成参数调节器（滑块/输入框）
    params = {
        "min_amount": {
            "label": "最小成交额(万元)",
            "value": 3000,
            "min": 0,
            "max": 100000,
            "step": 500,
        },
    }

    def prefilter(self, df: pd.DataFrame) -> bool:
        """L1 粗筛：全市场每只股票调用一次，只做最轻量判断，返回 False 直接淘汰。"""
        if df is None or len(df) < 20:
            return False
        return True

    def evaluate(self, code: str, df: pd.DataFrame, target_date: str,
                 check_bottom: bool = True) -> Optional[Signal]:
        """L2 精选：返回 Signal 表示命中，返回 None 表示不选。"""
        return None
