# -*- coding: utf-8 -*-
"""主窗口扫描/推送/涨跌家数等后台 QThread 适配层（从 main_window 拆出）。"""
import sys, os, re, importlib, json, logging, threading, time, hashlib, math
from datetime import datetime, timedelta
from pathlib import Path
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QMenu,
    QLabel, QPushButton, QTableWidget, QTableWidgetItem,
    QDateEdit, QTextEdit, QHeaderView, QProgressBar,
    QCalendarWidget, QComboBox, QCheckBox, QSpinBox, QLineEdit, QFormLayout,
    QStatusBar, QFrame, QSplitter, QTabWidget, QDialog, QStackedWidget,
    QStackedLayout, QFileDialog, QGridLayout, QMessageBox, QSizePolicy,
    QScrollArea, QButtonGroup
)
from PyQt5.QtCore import Qt, QDate, pyqtSignal, QSettings, QTimer, QPoint, QEvent
from PyQt5.QtGui import QFont, QIcon, QTextCharFormat, QColor
from ui.settings_schema import get_setting

from config import APP_NAME, APP_VERSION, ICON_FILE, ROOT_DIR, STRATEGY_DIR
from engine.app_settings import (INI_FORMAT, INI_PATH, NET_MODE_KEY, NET_PROXY_KEY,
                                 apply_network_config)
from domain import net_egress
from data import TdxProvider, MootdxProvider, PyTdxProvider, EltdxProvider
from data.name_fetch import clean_stock_name
from engine import (Scanner, TaskScheduler, FearGreedEngine, DetectionEngine,
                     check_mootdx, check_pytdx, check_eltdx, is_download_active)
from engine.task_registry import TaskRegistry
from engine.scan_mode import resolve_scan_mode
from engine.watchdog import TaskWatchdog
from ui.stall_watch import (is_stalled, is_suspend_gap,
                            capture_main_thread_stack, POLL_INTERVAL_S)
from ui.safe_worker import SafeWorker
from ui.analysis_workers import _AnalysisMonthThread, _AnalysisYearThread
from ui.overview_workers import _OverviewClosedDayWorker, _OverviewConceptMembersWorker
from ui.status_worker import _StatusWorker
from ui.analysis_budget import month_rows_hint
from ui.kline_widget import KLineWidget
from ui.kline_loader import (RealtimeOverlay, RT_MERGE_WINDOW, RT_OVERLAY_LIMIT,
                             merge_realtime_row)
from ui.utils import scaled_size, fs, disable_scroll_on_selectors, progress_log_line
from ui.nav_table import (_NavTable, NumericItem,  # 中栏/弹窗股票表格的滚轮与键盘导航
                          finish_table_fill)
from ui.fieldset import FieldsetGroupBox
from ui.theme import _tokens as theme_tokens
from ui.search_dialog import SearchDialog
from ui.turnover_view import TurnoverView
from ui.daily_push_panel import DailyPushPanel
from ui.intraday_timer import IntradayRefresher
from ui.settings_dialog import SettingsDialog  # 兼容再导出：设置弹窗已拆到本模块
from engine.push_chart import available as push_chart_available, draw_push_kline_png
from engine.image_host import PushPlusImageHost
from domain.stock import Signal


class ScanWorker(SafeWorker):
    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int, str)
    sig_result = pyqtSignal(list)
    sig_done = pyqtSignal()

    def __init__(self, scanner, strategy, date, prefixes=None, with_realtime=False,
                 cancel_event=None, parent=None):
        super().__init__(parent)
        self.scanner = scanner
        self.strategy = strategy
        self.date = date
        self.prefixes = prefixes
        self.with_realtime = with_realtime
        self.cancel_event = cancel_event

    def _run(self):
        try:
            signals = self.scanner.run(
                target_date=self.date, strategy=self.strategy,
                prefixes=self.prefixes,
                skip_l1=False, check_bottom=True,
                with_realtime=self.with_realtime,
                cancel_event=self.cancel_event,
                log_callback=lambda m: self.sig_log.emit(m),
                progress_callback=lambda c, t, cd: self.sig_progress.emit(c, t, cd),
            )
            self.sig_result.emit(signals)
        except Exception as e:
            self.sig_log.emit(f"[ERROR] {e}")
        self.sig_done.emit()


class PreScreenWorker(SafeWorker):
    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, scheduler, parent=None):
        super().__init__(parent)
        self.scheduler = scheduler

    def _run(self):
        try:
            self.scheduler.run_post_market_now(force=True)
        except Exception as e:
            self.sig_log.emit(f"[预筛选] 异常: {e}")
        self.sig_done.emit()


class PushNowWorker(SafeWorker):
    """托盘「立即推送」后台线程：交易时段重跑，非交易时段重发最近归档。"""
    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, scheduler, parent=None):
        super().__init__(parent)
        self.scheduler = scheduler

    def _run(self):
        try:
            self.scheduler.run_push_manual()
        except Exception as e:
            self.sig_log.emit(f"[立即推送] 异常: {e}")
        self.sig_done.emit()


class RerunPushWorker(SafeWorker):
    """托盘「重跑推送」后台线程：盘后按最新数据重跑最终选股并推送。"""
    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, scheduler, parent=None):
        super().__init__(parent)
        self.scheduler = scheduler

    def _run(self):
        try:
            self.scheduler.rerun_push_now()
        except Exception as e:
            self.sig_log.emit(f"[重跑推送] 异常: {e}")
        self.sig_done.emit()


class NameRefreshWorker(SafeWorker):
    """后台刷新股票名称表（ST/摘帽判定）：联网拉取全部在线执行，不占主线程。"""

    def __init__(self, scheduler, parent=None):
        super().__init__(parent)
        self.scheduler = scheduler

    def _run(self):
        sched = getattr(self, "scheduler", None)
        if sched is None:
            return
        fn = getattr(sched, "_refresh_stock_name_table", None)
        if fn is None:
            return
        try:
            fn()
        except Exception as e:
            self.sig_error.emit(f"名称表后台刷新失败: {e}")


class FGWorker(SafeWorker):
    sig_log = pyqtSignal(str)
    sig_result = pyqtSignal(dict)
    sig_done = pyqtSignal()

    def __init__(self, engine, mode, parent=None):
        super().__init__(parent)
        self.engine, self.mode = engine, mode

    def _run(self):
        try:
            r = self.engine.calculate(mode=self.mode)
            if r: self.sig_result.emit(r)
        except Exception as e:
            self.sig_log.emit(f"[ERROR] {e}")
        self.sig_done.emit()


class FGAutoWorker(SafeWorker):
    """贪恐自动补充：latest_date/cached 判断全部在后台线程执行。"""
    sig_log = pyqtSignal(str)
    sig_result = pyqtSignal(dict)
    sig_skip = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, engine, parent=None):
        super().__init__(parent)
        self.engine = engine

    def _run(self):
        try:
            target = self.engine.latest_data_date()
            if not target:
                self.sig_skip.emit("未找到本地日线日期，跳过自动计算")
                return
            cached = self.engine.latest_cached()
            if cached and str(cached.get("date", "")) == str(target):
                self.sig_skip.emit(f"最新交易日指数已存在 ({target})，无需自动计算")
                return
            self.sig_log.emit(f"数据更新完成，自动计算 {target} 贪恐指数...")
            r = self.engine.calculate(mode="post_market")
            if r:
                self.sig_result.emit(r)
        except Exception as e:
            self.sig_log.emit(f"[贪恐] 自动计算异常: {e}")
        finally:
            self.sig_done.emit()


# ── 【特殊备注：可回滚·贪恐V2】V2 后台任务（新增；回退删掉本段两个类即可）──────
class IndexQuoteWorker(SafeWorker):
    """四大指数报价/家数后台拉取（公开接口，8 秒超时）。

    只做一次网络请求 + 解析，失败发 sig_failed，主窗口保持上次数据，不影响其它功能。
    """

    sig_ok = pyqtSignal(dict)
    sig_failed = pyqtSignal()

    def __init__(self, parent=None, tdx_path="", provider=None):
        super().__init__(parent)
        self._tdx_path = tdx_path
        self._provider = provider

    def _run(self):
        from engine import index_breadth, market_session
        trading = False
        try:
            phase = market_session.intraday_phase(datetime.now())
            trading = phase not in (market_session.OFF_DAY,)
        except Exception:
            trading = False
        # 盘中：拿一次全市场实时行情，用本地数据源算当日涨跌家数（不依赖外部接口）
        quotes = {}
        if trading and self._provider is not None:
            try:
                quotes = self._provider.get_realtime_quotes(self._all_codes()) or {}
            except Exception:
                quotes = {}
        # 公开接口优先（还能给出沪深300 成分家数）；失败回落实时行情/本地日线
        rows = index_breadth.collect(self._tdx_path, live_quotes=quotes,
                                     allow_local_daily=not trading)
        if rows:
            self.sig_ok.emit(rows)
        else:
            self.sig_failed.emit()

    def _all_codes(self):
        """本地日线文件名 → 全部 A 股代码（用于盘中批量取行情）。"""
        import glob
        codes = []
        base = os.path.join(str(self._tdx_path or ""), "vipdoc")
        for market in ("sh", "sz"):
            for path in glob.iglob(os.path.join(base, market, "lday", "*.day")):
                code = os.path.basename(path)[2:-4]
                if code.startswith(("60", "68", "00", "30")):
                    codes.append(code)
        return codes


class EmotionWorker(SafeWorker):
    """贪恐 V2 后台任务：盘中算当日实时值 / 盘后补算序列。全市场读盘，必须后台跑。"""
    sig_log = pyqtSignal(str)
    sig_result = pyqtSignal(dict)
    sig_skip = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, service, mode, parent=None):
        super().__init__(parent)
        self.service, self.mode = service, mode
        self.did_work = False
        self.local_date = ""          # 本地日线最新日期（盘后检查一次取得）
        self.history_date = ""        # 贪恐序列最新日期
        self.completed_today = False  # 当天序列已补齐 → 调用方当天不再重复扫描

    def _check_after_close(self):
        """后台做一次盘后状态读取；旧测试桩只实现 needs_after_close 时兼容。"""
        status_fn = getattr(self.service, "after_close_status", None)
        if callable(status_fn):
            status = status_fn() or {}
            self.local_date = str(status.get("local_date") or "")
            self.history_date = str(status.get("history_date") or "")
            return bool(status.get("needed"))
        return bool(self.service.needs_after_close())

    def _run(self):
        try:
            if self.mode == "after_close":
                today = datetime.now().strftime("%Y%m%d")
                if not self._check_after_close():
                    self.completed_today = bool(
                        self.local_date == today
                        and self.history_date >= self.local_date)
                    self.sig_skip.emit("贪恐V2 序列已是最新，无需补算")
                    return
                self.did_work = True
                self.sig_log.emit("数据更新完成，补算贪恐 V2 序列...")
                self.service.ensure_history()
                snap = self.service.close_snapshot()
                try:
                    latest = self.service.latest_history_date()
                    if latest:
                        self.history_date = str(latest)
                except Exception:
                    pass
                self.completed_today = bool(
                    self.local_date == today and self.history_date >= self.local_date)
            else:
                self.sig_log.emit("计算当日盘中贪恐 V2（全市场实时）...")
                snap = self.service.intraday()
            if snap and not snap.get("error"):
                self.sig_result.emit(snap)
            elif snap:
                self.sig_log.emit("[贪恐V2] 本次未出值: %s" % snap.get("error"))
        except Exception as e:
            self.sig_log.emit(f"[贪恐V2] 计算异常: {e}")
        finally:
            self.sig_done.emit()


class SchedWorker(SafeWorker):
    """后台执行调度任务，避免阻塞 UI。"""
    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def _run(self):
        try:
            self.fn()
        except Exception as e:
            self.sig_log.emit(f"[ERROR] {e}")
        self.sig_done.emit()


