# -*- coding: utf-8 -*-
"""分析月/年扫描的后台 QThread 适配器（从 main_window 拆出的独立功能块）。"""
from PyQt5.QtCore import pyqtSignal

from ui.safe_worker import SafeWorker


class _AnalysisMonthThread(SafeWorker):
    sig_done = pyqtSignal(dict)
    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int, str)

    def __init__(self, scheduler, strategy, year, month, cancel_event,
                 strategy_hash="", force_overwrite=False,
                 overwrite_dates=None, archive_root="", parent=None):
        super().__init__(parent)
        self.scheduler = scheduler
        self.strategy = strategy
        self.year = year
        self.month = month
        self.cancel_event = cancel_event
        self.strategy_hash = strategy_hash
        self.force_overwrite = force_overwrite
        self.overwrite_dates = set(overwrite_dates or ())
        self.archive_root = str(archive_root or "")

    def _run(self):
        try:
            _kw = {}
            if self.archive_root:
                _kw["archive_root"] = self.archive_root
            stats = self.scheduler.run_screen_for_month(
                self.strategy, self.year, self.month,
                log_callback=lambda m: self.sig_log.emit(m),
                progress_callback=lambda i, t, d: self.sig_progress.emit(i, t, d),
                cancel_event=self.cancel_event,
                strategy_hash=self.strategy_hash,
                force_overwrite=self.force_overwrite,
                overwrite_dates=self.overwrite_dates, **_kw)
        except Exception as e:
            self.sig_log.emit(f"[\u5206\u6790] \u672c\u6708\u626b\u63cf\u5f02\u5e38: {e}")
            stats = {
                "scanned": 0, "total": 0, "skipped": 0,
                "nontrade": 0, "future": 0, "error": str(e),
            }
        self.sig_done.emit(stats)


class _AnalysisYearThread(SafeWorker):
    """年度补缺：逐月调用 run_screen_for_month(补缺)。"""

    sig_done = pyqtSignal(dict)
    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int, str)

    def __init__(self, scheduler, strategy, year, cancel_event,
                 strategy_hash="", parent=None):
        super().__init__(parent)
        self.scheduler = scheduler
        self.strategy = strategy
        self.year = year
        self.cancel_event = cancel_event
        self.strategy_hash = strategy_hash

    def _run(self):
        try:
            stats = self.scheduler.run_screen_for_year(
                self.strategy, self.year,
                log_callback=lambda m: self.sig_log.emit(m),
                progress_callback=lambda i, t, d: self.sig_progress.emit(i, t, d),
                cancel_event=self.cancel_event,
                strategy_hash=self.strategy_hash)
        except Exception as e:
            self.sig_log.emit(f"[分析] 年度扫描异常: {e}")
            stats = {"scanned": 0, "total": 0, "skipped": 0, "nontrade": 0,
                     "future": 0, "error": str(e)}
        self.sig_done.emit(stats)
