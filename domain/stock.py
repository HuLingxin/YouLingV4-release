
"""领域模型：股票、信号等纯数据结构，不依赖任何框架。"""
from dataclasses import dataclass, field

@dataclass
class Signal:
    """一只股票在某个日期的策略信号。"""
    code: str
    name: str
    date: str              # YYYYMMDD
    tag: str               # 信号标签，如 "3日"
    market: str            # 沪市主板 / 深市主板 / 创业板 / 科创板
    pct_chg: float = 0.0   # 当日涨跌幅
    score: float = 0.0     # 综合评分
    score_detail: dict = field(default_factory=dict)  # 分模块评分详情
    meta: dict = field(default_factory=dict)

@dataclass
class Candle:
    """单根 K 线。"""
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
