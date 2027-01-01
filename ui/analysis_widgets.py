# -*- coding: utf-8 -*-
"""分析页年份下拉（从 main_window 拆出的独立控件）。"""
from datetime import datetime

from PyQt5.QtWidgets import QComboBox


class _AnalysisYearCombo(QComboBox):
    """分析页年份下拉：近年在上（数据起点 2015），仍提供 value()/setValue() 兼容旧调用。"""

    _MIN_YEAR = 2015

    def __init__(self, parent=None):
        super().__init__(parent)
        cur = datetime.now().year
        for y in range(cur, self._MIN_YEAR - 1, -1):
            self.addItem(f"{y}年", y)
        self.setCurrentIndex(0)

    def value(self) -> int:
        v = self.currentData()
        try:
            return int(v)
        except (TypeError, ValueError):
            try:
                return int(str(self.currentText()).replace("年", ""))
            except Exception:
                return datetime.now().year

    def setValue(self, year):
        y = int(year)
        idx = self.findData(y)
        if idx < 0:
            self.addItem(f"{y}年", y)
            idx = self.findData(y)
        self.setCurrentIndex(idx)


