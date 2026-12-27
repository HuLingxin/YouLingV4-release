# -*- coding: utf-8 -*-
"""分钟 K 线读取与复权（复用日线 Adjuster，按分钟所属交易日折算）。"""
from data.minute_store import read_minute_df
from data.adjuster import Adjuster


class MinuteProvider:
    def __init__(self, data_dir, adjuster=None):
        self._data_dir = data_dir
        self._adjuster = adjuster if adjuster is not None else Adjuster(data_dir)

    def get_minute_kline(self, code, period, date_str="", adjust="none"):
        df = read_minute_df(self._data_dir, code, period, date_str=date_str)
        if df is None:
            return None
        if adjust != "none" and self._adjuster is not None:
            df = self._adjuster.adjust(code, df, adjust)  # 因子缺失时内部原样返回
        return df
