# -*- coding: utf-8 -*-
"""三日收益后台计算 Worker：避免在 GUI 线程读 K 线/复权因子导致界面卡顿。"""

from PyQt5.QtCore import pyqtSignal

from ui.safe_worker import SafeWorker


def calc_fwd_return(provider, code: str, date_str: str, adj: str):
    """计算三日收益：max(后3个交易日最高价) / 当日收盘 - 1，返回百分比数值。"""
    if not code or not date_str:
        return None
    try:
        df = provider.get_kline(code, 800, adjust=adj)
        if df is None or len(df) < 4:
            return None
        dates = [str(d) for d in df["date"].values]
        target = str(date_str)
        idx = None
        for j, d in enumerate(dates):
            if str(d).replace("-", "")[:8] == target:
                idx = j
                break
        if idx is None or idx + 3 >= len(df):
            return None
        close0 = float(df.iloc[idx]["close"])
        if close0 <= 0:
            return None
        high_fwd = max(
            float(df.iloc[idx + 1]["high"]),
            float(df.iloc[idx + 2]["high"]),
            float(df.iloc[idx + 3]["high"]),
        )
        return (high_fwd / close0 - 1.0) * 100.0
    except Exception:
        return None


class FwdReturnWorker(SafeWorker):
    """批量计算三日收益，完成后通过 sig_result 一次性回传。"""

    sig_result = pyqtSignal(int, list)  # request_id, [(code, date_str, value), ...]

    def __init__(self, provider, request_id, items, adj, parent=None):
        super().__init__(parent)
        self._provider = provider
        self._request_id = request_id
        self._items = items
        self._adj = adj

    def _run(self):
        results = []
        for code, date_str in self._items:
            if self.isInterruptionRequested():
                break
            results.append((code, date_str, calc_fwd_return(
                self._provider, code, date_str, self._adj)))
        self.sig_result.emit(self._request_id, results)
