# -*- coding: utf-8 -*-
"""状态摘要后台 worker（从 main_window 拆出的独立功能块）。"""
from PyQt5.QtCore import pyqtSignal

from ui.safe_worker import SafeWorker


class _StatusWorker(SafeWorker):
    """后台计算底部状态栏数据，避免 provider 全量扫描阻塞 UI 线程。"""
    sig_done = pyqtSignal(str)

    def __init__(self, provider, sname, ds_name, running, n_signals, parent=None):
        super().__init__(parent)
        self._provider = provider
        self._sname = sname
        self._ds_name = ds_name
        self._running = running
        self._n_signals = n_signals

    def _run(self):
        try:
            latest = self._provider.get_latest_date()
            n_stocks = len(self._provider.get_stock_list())
        except Exception:
            latest, n_stocks = "", 0
        lines = [
            f"策略: {self._sname}",
            f"数据源: {self._ds_name}",
            f"数据日期: {latest}",
            f"股票池: {n_stocks} 只",
            f"定时调度: {'运行中' if self._running else '已停止'}",
            f"选股结果: {self._n_signals} 只",
        ]
        self.sig_done.emit("\n".join(lines))


