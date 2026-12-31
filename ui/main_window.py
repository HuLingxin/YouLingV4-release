# -*- coding: utf-8 -*-
"""V4.0 主窗口 — 三列布局 (左控/中表/右图) + Fusion 风格"""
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
from ui.analysis_budget import month_rows_hint
from ui.kline_widget import KLineWidget
from ui.kline_loader import (RealtimeOverlay, RT_MERGE_WINDOW, RT_OVERLAY_LIMIT,
                             merge_realtime_row)
from ui.utils import scaled_size, fs, disable_scroll_on_selectors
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


def _normalize_watchlist_payload(data):
    if isinstance(data, dict):
        return {str(k): (str(v) if v else "") for k, v in data.items()}
    if isinstance(data, list):
        return {str(c): "" for c in data}
    return {}



# ── 数值排序辅助 ──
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


class _ExitCleanupWorker(SafeWorker):
    """托盘退出清理线程：隐藏 UI 后在后台停调度器、等待任务并释放进程池。"""

    def _run(self):
        parent = self.parent()
        if parent is None:
            return
        try:
            parent._do_exit_cleanup()
        except Exception as e:
            try:
                parent._log(f"[退出] 清理异常: {e}")
            except Exception:
                pass

# ========== SettingsDialog ==========

class _OneClickUpdateWorker(SafeWorker):
    """一键更新后台线程：本地更新包或远端发布版 → 下载校验 → staging。

    只做「准备」：远端检查、下载校验、解压到 temp/update/staged。真正的文件
    替换由独立进程完成（engine.updater.spawn_helper）——程序运行中无法替换自身。
    """

    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int)
    sig_staged = pyqtSignal(str, str)

    def __init__(self, parent=None, token="", local=False):
        super().__init__(parent)
        self._token = str(token or "").strip()
        self._local = bool(local)

    def _log(self, text):
        self.sig_log.emit("[更新] " + str(text))

    def _run(self):
        from engine import updater
        root = str(ROOT_DIR)
        if self._local:
            picked = updater.pick_local_package(
                os.path.join(root, updater.UPDATES_DIR_NAME), APP_VERSION)
            if not picked:
                self._log("updates 文件夹里没有比当前版本更新的更新包")
                return
            version, zip_path = picked
            self._log("使用本地更新包: %s（%s）" % (os.path.basename(zip_path), version))
        else:
            if not self._token:
                self._log("未配置更新令牌，无法自动更新；"
                          "可把更新包放进 updates 文件夹后用「从本地更新包安装」")
                return
            self._log("正在检查最新发布版...")
            info = updater.check_latest(self._token)
            if not updater.is_newer(info.version, APP_VERSION):
                self._log("已是最新版本 %s" % APP_VERSION)
                return
            version = info.version
            name = info.asset_name or ("YouLingV4.1_%s.zip" % version.lstrip("Vv"))
            zip_path = os.path.join(root, updater.UPDATE_TEMP_REL, name)
            self._log("发现新版本 %s，开始下载..." % version)
            updater.download_asset(
                info.asset_api_url or info.asset_url, zip_path, token=self._token,
                expected_sha256=info.sha256, expected_size=info.size,
                progress=lambda done, total: self.sig_progress.emit(done, total))

        staged_dir = os.path.join(root, updater.UPDATE_TEMP_REL, "staged")
        self._log("校验更新包...")
        stage = updater.stage_package(zip_path, staged_dir)
        ready = stage.version or version
        if not updater.is_newer(ready, APP_VERSION):
            self._log("更新包版本 %s 不高于当前版本 %s，已忽略" % (ready, APP_VERSION))
            return
        self._log("更新包就绪: %s（%d 个文件）" % (ready, len(stage.files)))
        self.sig_staged.emit(ready, staged_dir)



# ========== MainWindow ==========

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


class _OverviewClosedDayWorker(SafeWorker):
    """补「最近一个已收盘交易日」的概念定稿：官方板块指数快照，2 个请求 ~1.5 秒。

    盘前/非交易日点「刷新」时用：此时 snapshot 会拿到上一交易日的收盘值，
    直接写 intraday.json 会贴错日期，所以改为把它正确写进 days/{该交易日}.json。
    """

    sig_done = pyqtSignal(object)

    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self._svc = svc

    def _run(self):
        from engine.concept import compute as ccompute
        from engine.concept import store as cstore
        from engine.concept.service import latest_closed_day
        day = latest_closed_day(datetime.now())
        if not day:
            self.sig_done.emit({"skipped": "no_closed_day"})
            return
        pct = self._svc.official_index_pct()
        if not pct:
            self.sig_done.emit({"error": "官方板块指数取不到（检查 Key / 网络）"})
            return
        rows = ccompute.build_rows([b.to_dict() for b in self._svc.registry], {}, pct)
        cstore.save_day(day, rows, source="fuyao-index",
                        root=getattr(self._svc, "_root", None))
        n = sum(1 for r in rows if r.get("pct") is not None)
        self.sig_done.emit({"day": day, "boards": n})


class _OverviewConceptMembersWorker(SafeWorker):
    """点 Top5 概念 → 后台取该板块的成分股名单 + 每只成分股的当日涨跌幅。"""

    sig_done = pyqtSignal(object)

    def __init__(self, svc, name, name_map=None, parent=None):
        super().__init__(parent)
        self._svc = svc
        self._name = str(name or "")
        self._name_map = dict(name_map or {})

    def _run(self):
        try:
            from engine.concept import compute as cp
            reg = self._svc.registry
            board = (reg.by_name() or {}).get(self._name)
            if board is None:
                self.sig_done.emit({"name": self._name, "error": "板块目录里没有这个板块"})
                return
            # 成分股优先现取同花顺官方最新名单（一次请求 ~0.2 秒）；无 Key/失败用目录里的
            members, src = [], ""
            client = getattr(self._svc, "client", None)
            if client is not None:
                try:
                    members = list(client.constituents(board.thscode) or [])
                    if members:
                        src = "fuyao"
                except Exception:
                    members = []
            if not members:
                members = list(board.members or [])
                src = "catalog" if members else ""
            if not members:
                self.sig_done.emit({"name": self._name, "error": "该板块没有成分股数据"})
                return
            pct, psrc, _skip = self._svc.pct_for_codes(members)
            rows = []
            for m in members:
                code = cp.norm_code(m)
                if not code:
                    continue
                rows.append({"code": code,
                             "name": str(self._name_map.get(code) or ""),
                             "pct": pct.get(code)})
            # 有涨跌幅的排前（降序）；取不到涨跌幅的不丢，排最后
            rows.sort(key=lambda r: (r.get("pct") is None, -(r.get("pct") or 0.0)))
            self.sig_done.emit({"name": self._name, "rows": rows,
                                "total": len(rows), "source": psrc,
                                "member_source": src})
        except Exception as e:
            self.sig_done.emit({"name": self._name, "error": str(e)})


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


class MainWindow(QMainWindow):

    sig_log = pyqtSignal(str)
    sig_sched_signals = pyqtSignal(str, object)
    sig_sched_status = pyqtSignal(str, object)
    sig_data_sync_done = pyqtSignal()
    sig_stall_warn = pyqtSignal(str)
    sig_resume_detect = pyqtSignal()          # 休眠/挂起恢复 → 回主线程检测一次数据源
    sig_detect_finished = pyqtSignal()        # 检测线程结束（含异常）→ 主线程复位 UI/标记

    _TASK_LABELS = {
        "strategy_push": "策略推送",
        "data_sync": "数据下载",
        "post_market": "盘后预筛选",
    }
    # ── 数据源灯自动检测节拍（睡眠时 QTimer 不 fire，天然不检测）──
    # 「显示根数=全部」懒加载的硬上限：低配机不让内存无限涨（4800 根日线≈19 年，数组仅几MB）
    _KLINE_LAZY_MAX_BARS = 4800
    _SRC_DETECT_TRADE_INTERVAL_S = 3600.0     # 交易时段（8~18 点）：每小时
    _SRC_DETECT_OFF_INTERVAL_S = 10800.0      # 其余时段：降频到每 3 小时
    _SRC_DETECT_MIN_GAP_S = 120.0             # 任意两次检测的最小间隔（合并唤醒补触发）
    _SRC_STATE_TEXT = {"connected": "已连接", "failed": "失败", "unknown": "未检测"}
    # 【特殊备注：可回滚·贪恐V2】V2 面板盘中自动刷新间隔：与概念页同口径（120s），
    # 比盘中缓存 TTL（engine/emotion/config.py 的 INTRADAY_TTL_S=180s）短，
    # 每轮拿到的都是新鲜值。
    _EMOTION_INTRADAY_MS = 120 * 1000
    # 盘中定时计算点（每个交易日各算一次，不管贪恐面板是否可见）
    _EMOTION_SLOTS = ((10, 30), (11, 30), (13, 30), (14, 30))
    # 定时点窗口：tick 每 2 分钟一次，留 6 分钟窗口确保必命中
    _EMOTION_SLOT_WINDOW_MIN = 6
    # 打开面板触发的刷新节流：距上次计算不足 15 分钟则直接用缓存
    _EMOTION_MIN_GAP_S = 15 * 60
    # 并发门控：重任务权重预算（下载/分钟线=3，扫描/预筛选/分析=2，其余轻任务不受限）
    _TASK_BUDGET = 6
    _TASK_GATED_KINDS = ("download", "minute_download", "scan",
                         "prefilter", "analysis", "repair")
    # 股票表列宽安全范围：避免分栏缩放把列宽放大到不可见/污染配置
    _MIN_TABLE_COLUMN_WIDTH = 24
    _MAX_TABLE_COLUMN_WIDTH = 400
    _TABLE_DEFAULT_WIDTHS = {
        "_scan_table": [40, 70, 120, 120, 50, 50, 70, 80, 60],
        "_wl_table": [70, 80, 44, 90, 90],
        "_analysis_table": [70, 80, 120, 60, 70, 90, 80],
    }
    # 扫描表列宽持久化键：加「板块」列后列数变化，换键避免继承旧的 8 列宽度
    _SCAN_COL_WIDTHS_KEY = "window/col_widths_v2"
    # 三栏最小宽度兜底（px，随字体缩放）：只保证不被拖没，正常宽度由比例分配；
    # 左栏取 300 与内容固有最小宽度取大者，避免被中/右栏压到裁切（见 _install_pane_floors）
    _PANE_HARD_MINS = (300, 320, 220)       # 左 / 中 / 右
    # 三栏宽度下限比例（相对主分割器总宽）：窗口变窄时按比例收缩，
    # 避免固定像素下限吃光宽度、把 K 线挤成一条缝（合计 68%）
    _PANE_MIN_RATIOS = (0.12, 0.32, 0.24)   # 左 / 中 / 右
    # K 线(右栏)保底宽度占分割器总宽的比例，用于自愈重排
    _KLINE_MIN_RATIO = 0.28
    # 中栏底部面板(预筛选/自选)打开时上方内容占比：只按中栏自身高度分配，
    # 不再读右侧日志栏比例，避免"底部高度被日志栏绑定"
    _BOTTOM_PANEL_TOP_RATIO = 0.62
    # 三栏布局版本：比例制成型后，旧版按绝对像素保存的分割状态一次性丢弃
    _PANE_LAYOUT_VERSION = 2

    def __init__(self, tdx_path=""):
        super().__init__()
        title_text = APP_NAME + " " + APP_VERSION
        self.setWindowTitle(title_text)
        try:
            if ICON_FILE.exists():
                self.setWindowIcon(QIcon(str(ICON_FILE)))
        except Exception:
            pass

        self._settings = QSettings(INI_PATH, INI_FORMAT)
        self._stock_table_bases = {}
        self._programmatic_column_resize = False
        self._center_resize_timer = None
        self._column_save_timer = None
        self._scan_width_timer = None
        self._pane_rebalance_timer = None
        self._pane_prev_sizes = None
        self._splitter_save_timer = None
        self._pane_layout_ready = False
        self._analysis_status_text = ""
        self._system_status_text = ""
        self._last_post_download_ts = 0.0
        # 贪恐 V2 盘中定时计算：已算过的定时点 + 上次计算时间（15 分钟节流用）
        self._emotion_slots_done = {}
        self._emotion_intraday_last_run = None
        self._fg_build_worker = None
        self._fwd_return_cache = {}
        self._fwd_worker = None
        self._fwd_pending = None
        self._fwd_request_id = 0
        self._fwd_context = None
        self._kline_worker = None
        self._kline_rt_worker = None
        self._kline_rt_pending = None
        self._quitting = False
        self._kline_seq = 0
        self._kline_pending = None
        # 当日 K 线覆盖表（盘中预取，仅内存）：让点股首帧就带当日那根，省掉二次重绘
        self._rt_overlay = RealtimeOverlay()
        self._rt_overlay_worker = None
        self._rt_overlay_codes = []
        saved = self._settings.value("tdx_path", tdx_path) or tdx_path
        # 换机/换目录后旧绝对路径会失效，此时回退到程序目录内的 market_data
        try:
            if tdx_path and str(saved) != str(tdx_path) and not os.path.isdir(str(saved)):
                self._log(f"[数据目录] 已保存路径不可用，回退到程序目录: {saved} -> {tdx_path}")
                saved = tdx_path
                self._settings.setValue("tdx_path", str(saved))
            # 兜底路径也要落盘：否则「设置」里数据目录显示为空，点确定会把路径清掉
            if not str(self._settings.value("tdx_path", "") or "").strip():
                self._settings.setValue("tdx_path", str(saved))
        except Exception:
            pass
        self._task_registry = TaskRegistry()

        self._tdx_path = str(saved)
        self._init_provider(str(saved))
        self.scanner = Scanner(self.provider, adj_mode=self._scanner_adj_mode())
        self.fg_engine = FearGreedEngine(self.provider, tdx_path=self._tdx_path)
        self._rebind_fg_engine()

        self._init_detector()
        self._init_emotion_intraday_timer()   # 【特殊备注：可回滚·贪恐V2】盘中自动刷新
        self._init_index_quote_timer()        # 四大指数报价/家数（后台，公开数据）
        self._init_overview_concept_timer()   # 总览 Top5 概念：盘中快照每 2 分钟刷新

        self._load_strategies()
        # 调度器回调统一经 Qt 信号回主线程（emit 可跨线程，槽排队到主线程）
        self.sig_log.connect(self._log)
        self.sig_sched_signals.connect(self._on_sched_signals)
        self.sig_sched_status.connect(self._on_sched_status)
        self.sig_data_sync_done.connect(self._on_data_sync_complete)
        self._init_scheduler()
        self._init_watchdog()
        self._init_ui()
        self._show_cached_fg()
        disable_scroll_on_selectors(self)
        self._apply_theme()
        self._apply_screen_guard()
        self._init_stall_watchdog()
        self._startup_maintenance_pending = True
        self._cleanup_stale_analysis_stage_dirs()
        self._init_housekeeping_timer()
        self._init_health_check()

        self._log(APP_NAME + " " + APP_VERSION + " 就绪  |  "
                  "数据: " + type(self.provider).__name__ + "  |  "
                  "日期: --  |  股票: --")

        self._update_status()

        # 分栏状态的恢复推迟到首次 showEvent（窗口拿到最终尺寸之后），见 _restore_state：
        # 在 __init__(此时分割器只有最小宽度)里恢复会把三栏比例压成等分
        self._sync_sched_button()
        self._init_tray()
        self._hint_push_realtime_once()
        self._warm_l1_pool()
        self._check_holidays_background()

    def _apply_screen_guard(self):
        """小屏保护：窗口最小尺寸不得超过可用屏幕，否则 showMaximized() 铺不满。

        小屏或高缩放下可用分辨率可能小于界面最小尺寸，Qt 会按 minimumSizeHint
        限制窗口。这里显式放开到屏幕尺寸，并在日志中提示下调字体缩放。
        """
        scr = QApplication.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        hint = self.minimumSizeHint()
        if hint.width() <= avail.width() and hint.height() <= avail.height():
            return
        self.setMinimumSize(min(hint.width(), avail.width()),
                            min(hint.height(), avail.height()))
        self._log(f"屏幕可用区域 {avail.width()}x{avail.height()} 小于界面最小尺寸 "
                  f"{hint.width()}x{hint.height()}：已放开最小尺寸限制以铺满屏幕，"
                  f"如界面拥挤可在「设置 - 外观」下调字体缩放。")

    def _install_pane_floors(self):
        """三栏最小宽度只做「不被拖没」的小兜底，宽度分配交给比例规则。

        控件自身的最小宽度（左面板 scaled_size(300)、中栏表格等）是固定像素，
        小屏/高缩放下三栏叠加会吃光窗口宽度、把 K 线挤成一条缝；这里让分割器
        忽略控件自身的最小/建议宽度，改由 _rebalance_panes 按比例分配。
        """
        sp = getattr(self, "_main_h_splitter", None)
        if sp is None or sp.count() < 3 or getattr(self, "_pane_floors_ready", False):
            return
        for i, base in enumerate(self._PANE_HARD_MINS):
            widget = sp.widget(i)
            policy = widget.sizePolicy()
            policy.setHorizontalPolicy(QSizePolicy.Ignored)
            widget.setSizePolicy(policy)
            floor = scaled_size(base)
            if i == 0:
                # 左栏放的是固定宽度的分组控件，压到内容宽度以下会被裁切；
                # 取内容固有最小宽度兜底，宁可让中/右栏让位
                floor = max(floor, widget.minimumSizeHint().width())
            widget.setMinimumWidth(floor)
        self._pane_floors_ready = True

    def _schedule_pane_rebalance(self, prev_sizes, prev_width):
        """合并连续 resize 事件，只按最后一次的旧比例重排一次三栏。"""
        self._pane_prev_sizes = list(prev_sizes)
        self._pane_prev_width = prev_width
        if self._pane_rebalance_timer is None:
            self._pane_rebalance_timer = QTimer(self)
            self._pane_rebalance_timer.setSingleShot(True)
            self._pane_rebalance_timer.timeout.connect(self._rebalance_panes)
        self._pane_rebalance_timer.start(0)

    def _rebalance_panes(self):
        """窗口尺寸变化后按变化前的比例重排三栏。

        否则缩小窗口时压缩会全部落在最后一栏(K线)上——中/左栏保持原宽，
        K 线被挤成一条缝；放大时同理只有 K 线变宽。
        """
        sp = getattr(self, "_main_h_splitter", None)
        prev = getattr(self, "_pane_prev_sizes", None)
        prev_width = getattr(self, "_pane_prev_width", 0)
        self._pane_prev_sizes = None
        if sp is None or not prev or len(prev) < 3:
            return
        total, width = sum(prev), sp.width()
        if total <= 0 or width <= 0:
            return
        # 旧尺寸与旧宽度对不上（首次布局尚未完成）时不重排，避免按垃圾比例缩放
        if abs(total - prev_width) > 40:
            return
        target = self._proportional_pane_sizes(prev, width)
        if target is None:
            return
        sp.setSizes(target)
        self._heal_main_splitter()

    def _proportional_pane_sizes(self, sizes, width):
        """把 sizes 的比例映射到 width，并把低于比例下限的栏夹回下限。

        按比例下限补齐（收起的一栏保持收起），缺口从最宽的一栏扣；
        中栏(索引 1)吸收取整误差。返回 None 表示入参不可用（调用方保持现状）。
        """
        total = sum(sizes)
        if total <= 0 or width <= 0 or len(sizes) < 3:
            return None
        target = [max(0, int(round(s * width / total))) for s in sizes[:3]]
        deficit = 0
        for i, ratio in enumerate(self._PANE_MIN_RATIOS):
            floor = max(60, int(width * ratio))
            if target[i] <= 0 or target[i] >= floor:
                continue
            deficit += floor - target[i]
            target[i] = floor
        for i in sorted(range(3), key=lambda k: -target[k]):
            if deficit <= 0:
                break
            room = max(0, target[i] - max(60, int(width * self._PANE_MIN_RATIOS[i])))
            take = min(room, deficit)
            target[i] -= take
            deficit -= take
        target[1] += width - sum(target)
        if target[1] < 0 or sum(target) <= 0:
            return None
        return target

    def _scale_qss(self, qss, factor):
        """Scale font-size px values in QSS by percentage factor."""
        if factor is None:
            return qss
        def _repl(m):
            base = int(m.group(1))
            scaled = max(7, int(base * factor))
            return f"font-size: {scaled}px"
        return re.sub(r"font-size:\s*(\d+)px", _repl, qss)

    # ── 中间列按钮 QSS：构造期与换肤期共用同一来源（ui.theme._tokens）──
    def _theme_tokens_now(self):
        """主窗口当前主题的语义色表。"""
        return theme_tokens.palette(get_setting(self._settings, "theme") == "深色")

    def _center_tool_qss(self, checkable=False, tp=None, fs_pct=None):
        """中间列工具按钮（搜索/复制/分析/预筛选/自选/成交排行）。"""
        tp = tp or self._theme_tokens_now()
        qss = (
            f"QPushButton {{ background: {tp['surface_raised']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 12px; font-size: 20px; }}"
        )
        if checkable:
            qss += (
                f"QPushButton:checked {{ background: {tp['selected']}; "
                f"color: {tp['on_primary']}; border-color: {tp['selected']}; }}"
            )
        qss += (
            f"QPushButton:hover {{ background: {tp['hover']}; "
            f"border-color: {tp['focus']}; }}"
        )
        return self._scale_qss(qss, fs_pct) if fs_pct else qss

    def _center_mk_qss(self, tp=None, fs_pct=None):
        """市场筛选标签（全/沪/创/科）——下划线式选中态。"""
        tp = tp or self._theme_tokens_now()
        qss = (
            f"QPushButton {{ background: transparent; color: {tp['text_muted']}; "
            f"border: none; border-bottom: 2px solid transparent; padding: 2px 14px; "
            f"font-family: 'Microsoft YaHei'; font-size: 20px; font-weight: bold; }}"
            f"QPushButton:checked {{ color: {tp['info']}; "
            f"border-bottom: 2px solid {tp['info']}; }}"
            f"QPushButton:hover {{ color: {tp['text']}; }}"
        )
        return self._scale_qss(qss, fs_pct) if fs_pct else qss

    def _center_tag_qss(self, tp=None, fs_pct=None):
        """涨幅档位标签（全部/一档…七档）。"""
        tp = tp or self._theme_tokens_now()
        qss = (
            f"QPushButton {{ background: {tp['surface_raised']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 3px 0; font-family: 'Microsoft YaHei'; font-size: 15px; }}"
            f"QPushButton:checked {{ color: {tp['on_primary']}; "
            f"background: {tp['selected']}; border-color: {tp['selected']}; }}"
            f"QPushButton:hover {{ border-color: {tp['info']}; }}"
        )
        return self._scale_qss(qss, fs_pct) if fs_pct else qss

    # ── 贪恐条 QSS：构造期与换肤期共用同一来源（ui.theme._tokens）──
    def _fg_prog_qss(self, tp=None):
        """贪恐进度条（0 绿 → 50 黄 → 100 红）。"""
        tp = tp or self._theme_tokens_now()
        return (
            f"QProgressBar {{ background: {tp['surface_raised']}; "
            f"border: 1px solid {tp['border']}; border-radius: 2px; }}"
            f"QProgressBar::chunk {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            f"stop:0 {tp['success']}, stop:0.5 {tp['warn']}, "
            f"stop:1 {tp['danger']}); border-radius: 2px; }}"
        )

    def _fg_label_qss(self, color, font_base=None, bold=False):
        """贪恐条文本标签：颜色走 token，字号走 fs() 阶梯。"""
        qss = f"color: {color};"
        if font_base is not None:
            qss += (f" font-family: 'Microsoft YaHei';"
                    f" font-size: {fs(font_base)}px;")
        if bold:
            qss += " font-weight: bold;"
        return qss

    def _fg_btn_qss(self, primary=False, tp=None, fs_pct=None):
        """贪恐条按钮：主按钮=蓝色实心（走势），次按钮=描边（计算）。"""
        tp = tp or self._theme_tokens_now()
        if primary:
            qss = (
                f"QPushButton {{ background: {tp['selected']}; color: {tp['on_primary']}; "
                f"border: 1px solid {tp['focus']}; border-radius: {theme_tokens.RADIUS}px; "
                f"padding: 0 14px; font-size: 15px; font-weight: bold; }}"
                f"QPushButton:hover {{ background: {tp['info_hover']}; "
                f"border-color: {tp['info_soft']}; }}"
            )
        else:
            qss = (
                f"QPushButton {{ background: {tp['surface_raised']}; color: {tp['text']}; "
                f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
                f"padding: 0 12px; font-size: 13px; }}"
                f"QPushButton:hover {{ border-color: {tp['focus']}; }}"
            )
        return self._scale_qss(qss, fs_pct) if fs_pct else qss

    def _style_stock_table(self, table, bg_table, bg_log, border, fg, fs_pct):
        """统一股票表格样式：表头 19px、内容 18px，均居中，并随全局字体缩放。"""
        table.setStyleSheet(self._scale_qss(
            f"QTableWidget {{ background: {bg_table}; color: {fg}; gridline-color: {border}; "
            f"font-size: {theme_tokens.FONT_DATA['table_body']}px; }}"
            f"QTableWidget::item {{ text-align: center; padding: 2px 4px; }}"
            f"QHeaderView::section {{ background: {bg_log}; color: {fg}; border: 1px solid {border}; "
            f"padding: 4px; font-size: {theme_tokens.FONT_DATA['table_header']}px; }}",
            fs_pct,
        ))
        table.horizontalHeader().setDefaultAlignment(Qt.AlignCenter)

    def _apply_theme(self):
        """应用浅色/深色主题 + 字体百分比缩放。"""
        from PyQt5.QtGui import QPalette, QColor
        is_dark = get_setting(self._settings, "theme") == "深色"
        fs_pct = get_setting(self._settings, "font_scale") / 100.0
        app = QApplication.instance()
        # 应用默认字体按 font_scale 缩放（幂等：始终从基准字体出发，避免重复应用叠加）
        try:
            base = getattr(self, "_base_app_font", None)
            if base is None:
                base = QFont(app.font())
                self._base_app_font = base
            if base.pointSizeF() > 0:
                f = QFont(base)
                f.setPointSizeF(max(6.0, base.pointSizeF() * fs_pct))
                app.setFont(f)
        except Exception:
            pass
        tp = theme_tokens.palette(is_dark)
        if is_dark:
            # 与自绘 QSS 共用同一套 token：不再出现「系统灰底 + 自绘蓝黑控件」两套深色
            p = QPalette()
            p.setColor(QPalette.Window, QColor(tp["canvas"]))
            p.setColor(QPalette.WindowText, QColor(tp["text"]))
            p.setColor(QPalette.Base, QColor(tp["surface"]))
            p.setColor(QPalette.AlternateBase, QColor(tp["canvas"]))
            p.setColor(QPalette.ToolTipBase, QColor(tp["surface"]))
            p.setColor(QPalette.ToolTipText, QColor(tp["text"]))
            p.setColor(QPalette.Text, QColor(tp["text"]))
            p.setColor(QPalette.Button, QColor(tp["surface_raised"]))
            p.setColor(QPalette.ButtonText, QColor(tp["text"]))
            p.setColor(QPalette.BrightText, QColor(tp["danger"]))
            p.setColor(QPalette.Link, QColor(tp["info"]))
            p.setColor(QPalette.Highlight, QColor(tp["info"]))
            p.setColor(QPalette.HighlightedText, QColor(tp["on_primary"]))
            p.setColor(QPalette.Disabled, QPalette.Text, QColor(tp["text_muted"]))
            p.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(tp["text_muted"]))
            app.setPalette(p)
        else:
            app.setPalette(app.style().standardPalette())

        # 复选框指示器：Fusion 深色下默认边框与背景同色 → 统一用主题 token 自绘边框/选中底
        try:
            app.setStyleSheet(
                "QCheckBox::indicator { width: 14px; height: 14px; "
                f"border: 1px solid {tp['text_muted']}; border-radius: 3px; "
                f"background: {tp['surface']}; }}"
                f"QCheckBox::indicator:hover {{ border-color: {tp['focus']}; }}"
                f"QCheckBox::indicator:checked {{ background: {tp['primary']}; "
                f"border-color: {tp['primary']}; }}"
                f"QCheckBox::indicator:disabled {{ border-color: {tp['border']}; }}"
            )
        except Exception:
            pass

        # ── 主题颜色变量（唯一来源：ui.theme._tokens）──
        bg_table = tp["canvas"]; bg_log = tp["surface"]; border = tp["border"]; fg = tp["text"]
        btn_bg = tp["surface_raised"]; btn_fg = tp["text"]; btn_border = tp["border"]
        btn_hover_bg = tp["hover"]; btn_hover_border = tp["focus"]; trend_fg = tp["text_muted"]

        # ── 按钮 QSS ──
        # 顶部操作行(搜索/分析/每日推送/自选/成交排行/复制)字号取 20px：
        # 比中栏股票表(表头 19px / 内容 18px)大一些，与板块筛选行(全/主/创/科)一致
        btn_base = self._center_tool_qss(False, tp, fs_pct)
        for attr in ["_btn_search", "_btn_copy", "_btn_daily_push", "_wl_btn", "_btn_analysis", "_btn_turnover"]:
            w = getattr(self, attr, None)
            if w: w.setStyleSheet(btn_base)
        btn_cb = self._center_tool_qss(True, tp, fs_pct)
        for attr in ["_btn_daily_push", "_wl_btn", "_btn_analysis"]:
            w = getattr(self, attr, None)
            if w: w.setStyleSheet(btn_cb)
        # 左栏控制条 + 扫描区统一换肤（紧凑、控件高度封顶）
        self._style_left_controls(tp, fs_pct)

        # 板块筛选按钮 (全/主/创/科)
        mk_btn_style = self._center_mk_qss(tp, fs_pct)
        if hasattr(self, "_mk_btns"):
            for btn in self._mk_btns.values():
                btn.setStyleSheet(mk_btn_style)

        # 标签筛选按钮 (全部/一日/二日...)
        tag_btn_style = self._center_tag_qss(tp, fs_pct)
        if hasattr(self, "_tag_btns"):
            for btn in self._tag_btns.values():
                btn.setStyleSheet(tag_btn_style)

        # ── 表格/日志 QSS ──
        for attr in ["_scan_table", "_wl_table", "_analysis_table"]:
            w = getattr(self, attr, None)
            if w:
                self._style_stock_table(w, bg_table, bg_log, border, fg, fs_pct)
        tv = getattr(self, "_turnover_view", None)
        if tv is not None and getattr(tv, "_table", None) is not None:
            # 成交排行表格与其余股票表共用主题底色，避免中栏切到排行后仍显浅色
            self._style_stock_table(tv._table, bg_table, bg_log, border, fg, fs_pct)
        self._sync_op_row_button_heights()
        text_qss = self._scale_qss(
            f"QTextEdit {{ background: {bg_log}; color: {fg}; border: 1px solid {border}; font-size: 16px; }}",
            fs_pct,
        )
        for attr in ["_log_area", "_status_area"]:
            w = getattr(self, attr, None)
            if w: w.setStyleSheet(text_qss)
        if hasattr(self, "_kline"):
            self._kline.setStyleSheet(
                f"background-color: {tp['canvas_deep']};"
            )
        panel = getattr(self, "_minute_panel", None)
        if panel is not None and hasattr(panel, "apply_theme"):
            panel.apply_theme(is_dark)
        # 【特殊备注：可回滚·贪恐V2】贪恐 V2 面板换肤（按需创建，未打开时自动跳过）
        emo_panel = getattr(self, "_emotion_panel", None)
        if emo_panel is not None and hasattr(emo_panel, "apply_theme"):
            emo_panel.apply_theme(is_dark)
        self._style_analysis_cal_popup()

        # 字体缩放/主题变更会改变顶部控件最小宽度，重新按中栏宽度分配列宽
        if hasattr(self, "_main_h_splitter"):
            self._schedule_center_table_resize()

    def _sync_op_row_button_heights(self):
        """顶部操作行(搜索/分析/预筛选/自选/成交排行/复制)与表格表头(名称/代码…)高度保持一致，随字号缩放联动。"""
        target = 0
        for tbl_attr in ("_scan_table", "_analysis_table", "_wl_table"):
            tbl = getattr(self, tbl_attr, None)
            if tbl is not None:
                target = max(target, tbl.horizontalHeader().sizeHint().height())
        if target < 28:
            target = 32
        for attr in ("_btn_search", "_btn_analysis", "_btn_daily_push",
                     "_wl_btn", "_btn_copy", "_btn_turnover"):
            w = getattr(self, attr, None)
            if w is not None:
                # 操作行字号(20px)略大于表头(19px)：表头高度不够时按按钮自身高度兜底
                w.setFixedHeight(max(target, w.sizeHint().height()))

    def _on_left_v_moved(self, pos, index):
        """左列独立，不做跨列同步；只把布局变化延迟写盘。"""
        self._schedule_splitter_save()

    def _on_center_v_moved(self, pos, index):
        """中列独立：底部面板高度不与右侧日志栏联动；只把布局变化延迟写盘。"""
        self._schedule_splitter_save()

    def _on_right_v_moved(self, pos, index):
        """右列独立：日志栏高度不与中列底部面板联动；只把布局变化延迟写盘。"""
        self._schedule_splitter_save()

    def _on_main_h_splitter_moved(self, pos, index):
        """中栏宽度变化时，延迟到布局完成后按目标宽度重新分配表头。"""
        self._schedule_splitter_save()
        if not getattr(self, "_center_pane_width_ready", False):
            return
        self._schedule_center_table_resize()

    def _schedule_splitter_save(self):
        """拖动分界线后延迟写盘：既避免把拖动中间态写入配置，也保证托盘退出/更新退出不丢布局。"""
        if getattr(self, "_splitter_save_timer", None) is None:
            self._splitter_save_timer = QTimer(self)
            self._splitter_save_timer.setSingleShot(True)
            self._splitter_save_timer.timeout.connect(self._save_splitter_state)
        self._splitter_save_timer.start(400)

    def _save_splitter_state(self):
        """把四个分割器的当前状态写入配置（拖动去抖与 closeEvent 共用一份逻辑）。"""
        for key, attr in (("window/main_h_splitter", "_main_h_splitter"),
                          ("window/left_v_splitter", "_left_v_splitter"),
                          ("window/right_v_splitter", "_right_v_splitter"),
                          ("window/center_v_splitter", "_center_v_splitter")):
            sp = getattr(self, attr, None)
            if sp is None:
                continue
            self._settings.setValue(key, sp.saveState())
            if attr == "_main_h_splitter":
                # 像素尺寸另存一份：恢复时窗口太窄，按这个比例重算也能回到用户的分栏
                sizes = list(sp.sizes())
                self._settings.setValue("window/main_h_splitter_sizes", sizes)
                if len(sizes) >= 3:
                    # 左栏宽度按绝对值单独存：重启按像素还原，而不是按比例缩放
                    self._settings.setValue("window/main_left_width", int(sizes[0]))

    def _heal_main_splitter(self):
        """自愈三列分割：K线(右)保底宽度、中栏不超过约一半，防止中栏过宽/整列被拖消失。"""
        sp = getattr(self, "_main_h_splitter", None)
        if sp is None or sp.count() < 3:
            return
        sizes = sp.sizes()
        if len(sizes) < 3:
            return
        left, center, right = sizes
        total = sum(sizes)
        if total <= 0:
            return
        try:
            cmin = max(80, self._center_v_splitter.minimumSizeHint().width())
        except Exception:
            cmin = 80
        cmin = min(cmin, max(80, total - left - 80))
        avail = total - left
        rmin = min(scaled_size(360), max(120, avail - cmin),
                   max(120, int(total * self._KLINE_MIN_RATIO)))
        if right >= rmin and center <= int(round(avail * 0.55)):
            return
        want = max(cmin, min(int(round(avail * 0.52)), avail - rmin))
        want = min(want, max(120, avail - 120))
        if want <= 0 or want >= avail:
            return
        if abs(want - center) < 10 and right >= rmin:
            return
        sp.setSizes([left, want, total - left - want])

    def _main_splitter_right_width(self):
        """当前K线(右栏)宽度；主分割器不可用时返回 -1。"""
        sp = getattr(self, "_main_h_splitter", None)
        if sp is None or sp.count() < 3:
            return -1
        sizes = sp.sizes()
        return sizes[2] if len(sizes) >= 3 else -1

    def _main_splitter_center_width(self):
        """当前中栏宽度；主分割器不可用时返回 -1。"""
        sp = getattr(self, "_main_h_splitter", None)
        if sp is None or sp.count() < 3:
            return -1
        sizes = sp.sizes()
        return sizes[1] if len(sizes) >= 3 else -1

    def _pin_kline_width_after_toggle(self, prev_right, prev_center=None):
        """切换中栏视图(搜索/分析/预筛选/自选/成交排行)后钉住中/右分界线。

        不重复自愈重排：仅当布局把K线挤到保底宽度以下时才回补(窄窗急救)，
        其余情况一律恢复切换前的K线宽度，避免点一次按键分界线左右跳动。
        """
        sp = getattr(self, "_main_h_splitter", None)
        if sp is None or sp.count() < 3:
            return
        sizes = sp.sizes()
        if len(sizes) < 3:
            return
        left, _center, right = sizes
        total = sum(sizes)
        if total <= 0 or left <= 0:
            return
        # 中栏下限优先取「切换前的实际宽度」：minimumSizeHint() 在中栏切到
        # 成交排行等视图后会虚高，直接拿它当约束会把K线无谓压缩、分界线跳动。
        if prev_center and prev_center > 0:
            cmin = max(80, prev_center)
        else:
            try:
                cmin = max(80, self._center_v_splitter.minimumSizeHint().width())
            except Exception:
                cmin = 80
        cmin = min(cmin, max(80, total - left - 80))
        avail = total - left
        rmin = min(scaled_size(360), max(120, avail - cmin))
        prev = prev_right if prev_right and prev_right > 0 else right
        if prev >= rmin and right < rmin:
            # K线被布局压到保底以下：先回补再谈保持
            self._heal_main_splitter()
            return
        if prev < rmin and right >= rmin:
            return
        want = min(prev, avail - cmin)
        if want < 1:
            return
        if abs(want - right) > 1:
            sp.setSizes([left, total - left - want, want])

    def _schedule_center_table_resize(self):
        """合并连续拖动事件，避免每次 splitterMoved 都重复重排列宽。"""
        if getattr(self, "_center_resize_timer", None) is None:
            self._center_resize_timer = QTimer(self)
            self._center_resize_timer.setSingleShot(True)
            self._center_resize_timer.timeout.connect(self._apply_center_table_widths)
        self._center_resize_timer.start(0)

    def _apply_center_table_widths(self):
        """按中栏当前实际宽度重新分配三套股票表列宽，杜绝系数爆炸。"""
        sizes = self._main_h_splitter.sizes()
        if len(sizes) < 3 or int(sizes[1]) <= 0:
            return
        fallback_width = max(1, int(sizes[1]))
        for attr in ("_scan_table", "_wl_table", "_analysis_table"):
            self._distribute_table_columns(attr, fallback_width)
        self._schedule_stock_column_save()

    def _distribute_table_columns(self, attr, target_width):
        """按基础比例把 attr 表列宽分配到 target_width，列宽限制在安全范围。"""
        table = getattr(self, attr, None)
        if table is None or table.columnCount() == 0:
            return
        target = max(self._MIN_TABLE_COLUMN_WIDTH, int(target_width))
        max_allowed = min(target, self._MAX_TABLE_COLUMN_WIDTH)
        base_widths = self._table_base_widths(attr)
        total = sum(base_widths) or table.columnCount()
        self._programmatic_column_resize = True
        try:
            widths = []
            for col, base in enumerate(base_widths):
                desired = int(round(target * base / total))
                width = min(max(desired, self._MIN_TABLE_COLUMN_WIDTH), max_allowed)
                widths.append(width)
            if len(widths) > 1:
                widths[-1] = min(max(target - sum(widths[:-1]), self._MIN_TABLE_COLUMN_WIDTH), max_allowed)
            for col, width in enumerate(widths):
                table.setColumnWidth(col, width)
            table.horizontalScrollBar().setValue(0)
        finally:
            self._programmatic_column_resize = False

    def _table_base_widths(self, attr):
        """获取用于等比分配的基础列宽；手动调列后会被刷新。"""
        table = getattr(self, attr, None)
        if table is None:
            return []
        widths = self._stock_table_bases.get(attr)
        if not widths or len(widths) != table.columnCount():
            widths = [max(1, table.columnWidth(c)) for c in range(table.columnCount())]
            self._stock_table_bases[attr] = widths
        return list(widths)

    def _update_table_base_widths(self, attr):
        """用户手动拖动列宽后，刷新该表的基础比例。"""
        table = getattr(self, attr, None)
        if table is None:
            return
        self._stock_table_bases[attr] = [
            max(1, table.columnWidth(c)) for c in range(table.columnCount())
        ]

    def _sanitize_column_width(self, value):
        """恢复配置时过滤异常列宽；超范围返回 None，使用默认值。"""
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        if value < self._MIN_TABLE_COLUMN_WIDTH or value > self._MAX_TABLE_COLUMN_WIDTH:
            return None
        return value

    def _schedule_stock_column_save(self):
        """缩放结束后统一延迟保存，避免把拖动中间态写入配置。"""
        if getattr(self, "_column_save_timer", None) is None:
            self._column_save_timer = QTimer(self)
            self._column_save_timer.setSingleShot(True)
            self._column_save_timer.timeout.connect(self._save_all_stock_column_widths)
        self._column_save_timer.start(400)

    def _save_all_stock_column_widths(self):
        self._save_scan_column_widths()
        self._save_analysis_column_widths()
        self._save_wl_column_widths()

    def resizeEvent(self, event):
        """窗口尺寸变化时也重排中栏表头，避免仅拖分界线才触发。"""
        sp = getattr(self, "_main_h_splitter", None)
        prev = list(sp.sizes()) if sp is not None and sp.count() >= 3 else None
        prev_width = sp.width() if sp is not None else 0
        super().resizeEvent(event)
        if sp is not None:
            self._schedule_center_table_resize()
            # 首次布局(showEvent 之前)不重排：那时分栏还没恢复，prev 是窄宽度下的等分垃圾值
            if prev is not None and getattr(self, "_pane_layout_ready", False):
                self._schedule_pane_rebalance(prev, prev_width)

    def showEvent(self, event):
        """窗口拿到最终尺寸后恢复分栏状态，并记录中栏初始宽度供拖拽时计算缩放比例。"""
        super().showEvent(event)
        if not getattr(self, "_state_restored", False):
            self._state_restored = True
            # 恢复必须在最终宽度下进行：窄宽度 restoreState 会把三栏比例压成等分
            self._restore_state()
        if not getattr(self, "_pane_layout_ready", False):
            # 取消 showEvent 之前(小尺寸阶段)排下的重排，避免覆盖刚恢复的比例
            self._pane_prev_sizes = None
            self._pane_layout_ready = True
        if not getattr(self, "_center_pane_width_ready", False) and hasattr(self, "_main_h_splitter"):
            sizes = self._main_h_splitter.sizes()
            if len(sizes) >= 3:
                self._center_pane_width = max(1, int(sizes[1]))
                self._center_pane_width_ready = True
            self._schedule_center_table_resize()
        if not getattr(self, "_splitter_healed_once", False):
            self._splitter_healed_once = True
            QTimer.singleShot(0, self._heal_main_splitter)

    def _restore_state(self):
        """恢复分栏状态与股票表列宽。

        只在首次 showEvent（窗口已拿到最终尺寸）里调用：在 __init__ 里恢复时
        分割器只有最小宽度，宽度不足以容纳三栏最小宽度合计时 restoreState
        会把比例压成等分（返回 True 但比例已丢）。
        """
        self._restore_splitter_states()
        col_widths = self._settings.value(self._SCAN_COL_WIDTHS_KEY, None)
        if col_widths and hasattr(self, "_scan_table"):
            for c, w in enumerate(col_widths):
                safe_w = self._sanitize_column_width(w)
                if c < self._scan_table.columnCount() and safe_w is not None:
                    self._scan_table.setColumnWidth(c, safe_w)
                elif c < self._scan_table.columnCount():
                    self._scan_table.setColumnWidth(c, self._TABLE_DEFAULT_WIDTHS["_scan_table"][c])

    def _restore_splitter_states(self):
        """恢复四个分割器；主分割器再按保存比例重算并夹到比例下限。"""
        sp = getattr(self, "_main_h_splitter", None)
        main_state = self._settings.value("window/main_h_splitter", None)
        if self._settings.value("window/pane_layout_version", 0, type=int) < self._PANE_LAYOUT_VERSION:
            # 旧状态是在固定像素坐标系(窗口宽度可到 2240)里保存的，套进按比例布局会歪
            self._settings.remove("window/main_h_splitter")
            self._settings.remove("window/main_h_splitter_sizes")
            self._settings.setValue("window/pane_layout_version", self._PANE_LAYOUT_VERSION)
            main_state = None
        if main_state and sp is not None:
            sp.restoreState(main_state)
        # 按保存比例重算：窗口比三栏最小宽度合计还窄时 restoreState 会退化成等分
        saved_sizes = self._saved_pane_sizes()
        if sp is not None and saved_sizes is not None:
            target = self._proportional_pane_sizes(saved_sizes, sp.width())
            if target is not None and target != list(sp.sizes()):
                sp.setSizes(target)
        # 左栏宽度按用户上次拖到的绝对值还原（比例重算只保证中/右，左栏以像素为准）
        self._restore_left_pane_width(sp)
        left_state = self._settings.value("window/left_v_splitter", None)
        if left_state and hasattr(self, "_left_v_splitter"):
            self._left_v_splitter.restoreState(left_state)
        right_state = self._settings.value("window/right_v_splitter", None)
        if right_state and hasattr(self, "_right_v_splitter"):
            self._right_v_splitter.restoreState(right_state)
        center_state = self._settings.value("window/center_v_splitter", None)
        if center_state and hasattr(self, "_center_v_splitter"):
            self._center_v_splitter.restoreState(center_state)

    def _saved_pane_sizes(self):
        """上次保存的主分割器像素尺寸（比例来源）；不是 3 个整数时返回 None。"""
        raw = self._settings.value("window/main_h_splitter_sizes", None)
        if not isinstance(raw, (list, tuple)) or len(raw) != 3:
            return None
        try:
            return [int(x) for x in raw]
        except (TypeError, ValueError):
            return None

    def _restore_left_pane_width(self, sp):
        """把左栏还原到用户上次拖到的绝对宽度（比例重算不覆盖左栏像素）。"""
        raw = self._settings.value("window/main_left_width", None)
        if sp is None or sp.count() < 3 or not isinstance(raw, int):
            return
        left_w = int(raw)
        total = sp.width()
        sizes = list(sp.sizes())
        if total <= 0 or len(sizes) < 3:
            return
        right = sizes[2]
        try:
            lmin = max(0, int(sp.widget(0).minimumWidth() or 0))
        except Exception:
            lmin = 0
        if left_w <= 0:
            left = 0
        else:
            left = max(lmin, min(left_w, max(0, total - max(120, right) - 80)))
        center = total - left - right
        if center >= 80 and [left, center, right] != sizes:
            sp.setSizes([left, center, right])

    # ── 系统托盘（挂起后台运行） ──
    def _warm_l1_pool(self):
        """后台预热 L1 多进程池, 首次扫描免 spawn 等待。"""
        class _WarmThread(SafeWorker):
            def _run(self):
                try:
                    if self.isInterruptionRequested():
                        return
                    st = self.parent()._current_strategy
                    if st is None:
                        return
                    self.parent().scanner.warm_l1_pool(st)
                    if self.isInterruptionRequested():
                        self.parent().scanner.shutdown_l1_pool()
                except Exception:
                    pass
        self._l1_warm_thread = _WarmThread(self)
        self._track_task("L1预热", kind="warm", weight=1, thread=self._l1_warm_thread)
        self._l1_warm_thread.start()


    def _check_holidays_background(self):
        """后台顺带校准节假日（不联网则静默，结果写日志，不阻塞 UI）。"""
        if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
            return  # 测试环境下跳过联网校准，避免拖慢测试/写真实缓存
        class _HolidayThread(SafeWorker):
            sig_log = pyqtSignal(str)

            def _run(self):
                try:
                    if self.isInterruptionRequested():
                        return
                    from domain.calendar import calibrate_holidays, holiday_status
                    result = calibrate_holidays()
                    if self.isInterruptionRequested():
                        return
                    years = result.get("years", {})
                    ok = [y for y, st in years.items() if st == "ok"]
                    status = holiday_status()
                    info = status.get("years", {})
                    last = status.get("last_check", {})
                    if ok:
                        msgs = ["%s 年官方节假日已更新（%d 天休市，来源 %s）"
                                % (y, info.get(y, {}).get("count", 0),
                                   "、".join(sorted(info.get(y, {}).get("sources") or {}))
                                   or "未知")
                                for y in ok]
                        self.sig_log.emit(f"[节假日校准] {'；'.join(msgs)}")
                    elif years and all(st == "skipped" for st in years.values()):
                        self.sig_log.emit(
                            "[节假日校准] 官方节假日已在复核期内（%d 天 TTL），无需联网"
                            % status.get("ttl_days", 7))
                    else:
                        # 未发布 / 不完整 / 源不可用分开说（次年末发布是正常情况，不是故障）
                        for y, st in sorted(years.items()):
                            if st == "ok":
                                continue
                            reason = (last.get(y) or {}).get("reason") or "error"
                            text = {"unpublished": "官方安排尚未发布，沿用预估日历，7 天后复核",
                                    "incomplete": "数据不完整，本轮不采用（保留预估）",
                                    "error": "数据源不可用，次日自动重试"}.get(reason, "未校准")
                            self.sig_log.emit(f"[节假日校准] {y} 年：{text}")
                except Exception as e:
                    self.sig_log.emit(f"[节假日校准] 异常: {e}")
        self._holiday_thread = _HolidayThread(self)
        self._holiday_thread.sig_log.connect(self._log)
        self._track_task("节假日校准", kind="holiday", weight=1, thread=self._holiday_thread)
        self._holiday_thread.start()

    def _init_tray(self):
        """创建系统托盘图标与菜单；托盘不可用时置 None 回退原行为。"""
        from PyQt5.QtWidgets import QSystemTrayIcon, QMenu
        from PyQt5.QtGui import QIcon, QPixmap, QPainter, QColor, QFont
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self._tray = None
            return
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor("#1f6feb"))
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(4, 4, 56, 56, 12, 12)
        painter.setPen(QColor("#ffffff"))
        painter.setFont(QFont("Microsoft YaHei", 30, QFont.Bold))
        painter.drawText(pm.rect(), Qt.AlignCenter, "灵")
        painter.end()

        self._tray = QSystemTrayIcon(QIcon(pm), self)
        self._tray.setToolTip(f"{APP_NAME} {APP_VERSION} — 后台运行中")
        menu = QMenu()
        self._tray_menu = menu
        self._add_tray_menu_item(menu, "示主界面", self._tray_show)
        self._add_tray_menu_item(menu, "立即推送", self._tray_run_push_now)
        # 「重跑推送」：仅交易日 15:35 后可用（最新交易日数据已下载）；盘中整条置灰，
        # 点击弹说明（不做归档重发、不做实时重跑）
        act_rerun = self._add_tray_menu_item(menu, "重跑推送", self._tray_rerun_push)
        self._rerun_menu_label = act_rerun.defaultWidget()
        menu.aboutToShow.connect(self._update_rerun_menu_state)
        self._update_rerun_menu_state()
        self._add_tray_menu_item(menu, "一键更新", self._tray_one_click_update)
        menu.addSeparator()
        # 退出项标红警示（QMenu 不支持单条目配色，四行统一走 QWidgetAction+QLabel）
        self._add_tray_menu_item(menu, "退出软件", self._quit_app, color="#f85149")
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    # 托盘菜单行统一样式：四行字体/对齐/行高一致，仅「退出软件」多一层红色
    _TRAY_ITEM_PADDING = "padding:6px 22px;"

    def _add_tray_menu_item(self, menu, text, slot, color=None):
        """托盘菜单统一行：QLabel + QWidgetAction。

        QMenu 不支持按条目配色，且普通 QAction 与 QWidgetAction 的字体/行高/
        对齐各不相同；这里四行都走 QLabel，保证与菜单字体同源、仅颜色有别。
        """
        from PyQt5.QtWidgets import QWidgetAction
        act = QWidgetAction(menu)
        label = QLabel(text)
        label.setFont(menu.font())
        label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        label.setStyleSheet(
            (f"color:{color}; " if color else "")
            + f"background:transparent; {self._TRAY_ITEM_PADDING}")
        act.setDefaultWidget(label)
        menu.addAction(act)
        act.triggered.connect(slot)
        return act

    def _tray_show(self):
        """从托盘恢复主窗口：总是最大化铺满整个屏幕。

        隐藏中的窗口直接 showMaximized() 有时会沿用旧的最小尺寸（恢复后铺不满），
        先 showNormal() 让窗口系统按当前屏幕重新落位。
        """
        self.showNormal()
        self.showMaximized()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason):
        from PyQt5.QtWidgets import QSystemTrayIcon
        if reason == QSystemTrayIcon.DoubleClick:
            self._tray_show()

    def _tray_run_push_now(self):
        """托盘菜单：立即推送（后台执行，不打开主界面、不弹系统气泡）。"""
        self._start_push_worker("立即推送", "_push_now_worker")

    def _tray_rerun_push(self):
        """托盘菜单：重跑推送（盘后按最新数据重跑并推送；盘中给出说明）。"""
        if not self._rerun_push_allowed():
            self._warn_rerun_push_disabled()
            return
        self._start_push_worker("重跑推送", "_rerun_push_worker", RerunPushWorker)

    def _start_push_worker(self, label: str, attr: str, worker_cls=None):
        """托盘推送统一后台化：两个入口互斥，避免同时跑两次全市场扫描。"""
        scheduler = getattr(self, "scheduler", None)
        if scheduler is None:
            self._log(f"[{label}] 调度器未初始化")
            return
        for _other in ("_push_now_worker", "_rerun_push_worker"):
            w = getattr(self, _other, None)
            if w is not None and w.isRunning():
                self._log(f"[{label}] 已有推送任务在运行，跳过")
                return
        self._log(f"[{label}] 手动触发")
        worker = (worker_cls or PushNowWorker)(scheduler)
        if self._track_task(label, kind="general", weight=1, thread=worker) is None:
            self._log(f"[{label}] 已有重任务在运行，取消本次触发")
            return
        worker.sig_log.connect(self._log)
        setattr(self, attr, worker)
        worker.start()

    @staticmethod
    def _rerun_push_allowed(now=None) -> bool:
        """托盘「重跑推送」可执行时段：交易日 15:35 后（与调度器口径一致）。

        盘中（09:25~15:05）与 15:05~15:35 的数据/预筛选窗口都置灰：前者应走
        「立即推送」实时重跑，后者最新交易日数据/观察名单通常尚未就绪。
        """
        from domain.calendar import is_trade_day
        now = now or datetime.now()
        return bool(is_trade_day(now) and now.hour * 100 + now.minute >= 1535)

    def _update_rerun_menu_state(self):
        """托盘菜单弹出前刷新「重跑推送」配色：盘中/未到盘后置灰。"""
        lbl = getattr(self, "_rerun_menu_label", None)
        if lbl is None:
            return
        try:
            if self._rerun_push_allowed():
                lbl.setStyleSheet(
                    f"background:transparent; {self._TRAY_ITEM_PADDING}")
            else:
                lbl.setStyleSheet(
                    f"color:#8b949e; background:transparent; {self._TRAY_ITEM_PADDING}")
        except Exception:
            pass

    def _warn_rerun_push_disabled(self):
        """未到盘后时段点「重跑推送」：弹窗说明并中止（绝不动归档重发）。"""
        self._log("[重跑推送] 当前未到盘后时段，已忽略")
        try:
            QMessageBox.information(
                self, "重跑推送",
                "当前未到盘后时段，无法按最新数据重跑推送。\n\n"
                "「重跑推送」在交易日 15:35 后（最新交易日数据下载完成）可用；\n"
                "盘中重跑实时结果或重发最近一次结果，请使用「立即推送」。")
        except Exception as e:
            self._log(f"[重跑推送] 提示弹窗失败: {e}")

    def _tray_notify(self, title, msg):
        """挂起（窗口不可见）时弹托盘气泡，可见时静默。"""
        tray = getattr(self, "_tray", None)
        if tray is not None and not self.isVisible():
            from PyQt5.QtWidgets import QSystemTrayIcon
            tray.showMessage(title, msg, QSystemTrayIcon.Information, 3000)

    def start_hidden_to_tray(self) -> bool:
        """开机自启动选择「最小化启动」时调用：不显示主窗口，只驻留托盘。

        与 closeEvent 的「挂起」同一语义（窗口不可见、后台定时任务继续跑），
        区别在启动阶段：窗口从未 show 过，所以不必 ignore 关闭事件，也不会走
        showEvent 里的分栏恢复。返回 True 表示已进入托盘驻留。

        托盘不可用时返回 False，调用方必须照常显示窗口——否则会变成
        「进程在后台跑、却没有任何入口能打开界面」。
        """
        if getattr(self, "_tray", None) is None:
            return False
        self._tray_notify(APP_NAME, "已随开机在后台启动（最小化启动），双击托盘图标可打开主界面")
        return True

    def _abort_bg_minute_download(self) -> bool:
        """推送让路：中断后台分钟线线程（返回是否确有在跑的分钟任务）。

        注意：本方法由调度器的工作线程调用，日志必须走 sig_log 信号回主线程，
        不能直接碰 Qt 控件。
        """
        bg = getattr(self, "_bg_minute_downloader", None)
        if bg is None:
            return False
        try:
            if not bg.isRunning():
                return False
            bg.abort()
            self.sig_log.emit("[分钟] 推送优先，已请求中断后台分钟线下载（推送结束后自动补跑）")
            return True
        except Exception:
            return False

    def _resume_bg_minute_download(self, _attempt: int = 0) -> bool:
        """推送结束后补跑让路的后台分钟线（审查/去重仍排在分钟线之后）。"""
        try:
            s = self._settings
            if not s.value("task/minute_download/enabled", False, type=bool):
                return False
            bg = getattr(self, "_bg_minute_downloader", None)
            if bg is not None and bg.isRunning():
                # 被中断的线程还在退出：等它 finished（主线程队列连接）后再补跑，
                # 避免与它抢同一个下载会话；钩子只挂一次
                if not getattr(self, "_bg_minute_resume_hooked", False):
                    try:
                        bg.finished.connect(self._on_bg_minute_finished_resume)
                        self._bg_minute_resume_hooked = True
                    except Exception:
                        pass
                self.sig_log.emit("[分钟] 让路的分钟线线程仍在退出，待其结束后自动补跑")
                return True
            self._auto_start_minute_download(audit_after=True)
            return True
        except Exception as e:
            self.sig_log.emit(f"[分钟] 推送后补跑启动异常: {e}")
            return False

    def _on_bg_minute_finished_resume(self):
        """让路的分钟线线程退出后（主线程回调）补跑一次，审查/去重在其后。"""
        self._bg_minute_resume_hooked = False
        try:
            QTimer.singleShot(
                500, lambda: self._auto_start_minute_download(audit_after=True))
        except Exception as e:
            self.sig_log.emit(f"[分钟] 推送后补跑启动异常: {e}")

    def _auto_start_minute_download(self, audit_after: bool = False,
                                    start_date: str = "", end_date: str = ""):
        """日线后台下载完成后，若开启「自动下载分钟线」则顺延触发（先日线后分钟线）。

        audit_after=True 时（一键维护、分钟线开关开启），完整性审查/去重放到
        分钟线下载完成之后执行，保证审查覆盖刚下载的分钟数据。
        start_date/end_date 同时非空 = 一键维护的区间模式：按区间走 fill 路径
        （源端深度自然截止），留空保持现状（depth_days + auto_repair + repair_depth）。
        """
        try:
            s = self._settings
            if not s.value("task/minute_download/enabled", False, type=bool):
                return
            sched = getattr(self, "scheduler", None)
            if getattr(sched, "_push_priority", False):
                # 第 4 批：推送优先窗口内分钟线一律让路，推送结束后统一补跑
                sched._minute_deferred = True
                sched._minute_deferred_ui = True
                self._log("[分钟] 推送优先中，分钟线下载顺延到推送结束后")
                return
            bg = getattr(self, "_bg_minute_downloader", None)
            if bg is not None and bg.isRunning():
                self._log("[分钟] 分钟线下载已在后台进行，跳过")
                return
            depth = int(s.value("task/minute_download/depth", 22) or 22)
            work = s.value("data_storage/work_dir", "")
            data_dir = work if os.path.isdir(work) else self._tdx_path
            from engine.minute_process_worker import MinuteDownloadProcessWorker as MinuteDownloadWorker
            from engine.scheduler import minute_periods_setting
            from ui.data_dialog import _format_minute_finished
            periods = minute_periods_setting()
            if start_date and end_date:
                # 区间模式：按同一起止日期补齐；超出源端深度由数据源自然截止
                self._log(f"[分钟] 区间模式: {start_date} ~ {end_date}"
                          "（1分约 4~5 个月、15分约 2 年，超出部分自然截止）")
                w = MinuteDownloadWorker(data_dir, periods, depth_days=depth,
                                         start_date=start_date, end_date=end_date,
                                         auto_repair=False, post_audit=audit_after)
            else:
                self._log("[分钟] 后台下载周期: " + "/".join(f"{p}分" for p in periods))
                w = MinuteDownloadWorker(data_dir, periods, depth_days=depth,
                                         auto_repair=True, post_audit=audit_after)

            def _bg_minute_progress(c, t):
                if c < 0:
                    self._log(f"[分钟] 连接数据源... ({-c}%)")
                    return
                step = max(t // 20, 1)
                if c % step == 0 or c == t:
                    pct = c * 100 // max(t, 1)
                    bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
                    self._log(f"[分钟] [{bar}] {pct:3d}% {c}/{t}")

            w.sig_progress.connect(_bg_minute_progress)
            w.sig_log.connect(lambda m: self._log(m))

            # 用主窗口的绑定方法接收（自动排队回主线程），报告里的弹窗才是安全的
            w.sig_finished.connect(self._on_bg_minute_finished)
            self._bg_minute_downloader = w
            if self._track_task("分钟线下载", kind="minute_download", weight=3, thread=w) is None:
                self._bg_minute_downloader = None
                self._log("[分钟] 已有重任务在运行，分钟线下载顺延")
                return
            w.start()
            self._log("[分钟] 日线下载完成，自动开始下载分钟线...")
        except Exception as e:
            self._log(f"[分钟] 自动下载启动异常: {e}")

    def start_data_maintenance(self):
        """一键维护接口：后台执行日线智能补全 → 复权 → 指数 → 审查/去重 → 分钟线。

        供任务配置/托盘等外部入口调用，返回是否成功启动。数据维护页内的按钮
        仍保留原有交互，不会经过此接口。
        """
        try:
            bg = getattr(self, "_bg_downloader", None)
            if bg is None or not bg.isRunning():
                bg = getattr(self, "_startup_download_worker", None)
            if bg is not None and bg.isRunning():
                if bg is getattr(self, "_startup_download_worker", None):
                    label = "启动自动维护"
                else:
                    label = "后台日线下载"
                self._log(
                    f"[维护] 已有「{label}」正在后台下载，一键维护跳过"
                    "（缺失数据正在补齐，进度见日志）")
                if hasattr(self, "_status"):
                    self._status.showMessage(
                        f"一键维护：检测到「{label}」正在后台运行，无需重复触发；"
                        "数据补齐后会自动完成审查/去重", 6000)
                return False
            work = self._settings.value("data_storage/work_dir", "")
            data_dir = work if os.path.isdir(work) else self._tdx_path
            if not data_dir or not os.path.isdir(data_dir):
                self._log("[维护] 数据目录无效，一键维护取消")
                return False

            from engine.downloader import DownloadWorker
            w = DownloadWorker(data_dir, mode="smart", start_date="20180101")

            def _maint_progress(c, t, code):
                if c < 0:
                    self._log(f"[维护] 连接数据源... ({-c}%)")
                    return
                step = max(t // 20, 1)
                if c % step == 0 or c == t:
                    pct = c * 100 // max(t, 1)
                    bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
                    self._log(f"[维护] [{bar}] {pct:3d}% {c}/{t}")

            w.sig_progress.connect(_maint_progress)
            w.sig_log.connect(lambda m: self._log(m))

            w.sig_finished.connect(self._on_maintenance_daily_finished)
            minute_auto = bool(self._settings.value(
                "task/minute_download/enabled", False, type=bool))
            w.audit_after_minute = minute_auto  # 分钟线开启时审查/去重放到分钟线之后

            def _maint_done():
                self._notify_post_download("maintenance", start_minute=True,
                                           audit_after=minute_auto)
            w.finished.connect(_maint_done)
            self._bg_downloader = w
            if self._track_task("一键维护", kind="download", weight=3, thread=w) is None:
                self._bg_downloader = None
                self._log("[维护] 已有重任务在运行，一键维护顺延")
                return False
            self._begin_maint_report(data_dir)
            w.start()
            order = ("日线 → 复权 → 指数 → 分钟线 → 审查/去重"
                     if minute_auto else
                     "日线 → 复权 → 指数 → 审查/去重")
            self._log(f"[维护] 一键维护已启动：{order}"
                      + ("（审查/去重顺延到分钟线之后）" if minute_auto else ""))
            return True
        except Exception as e:
            self._log(f"[维护] 一键维护启动异常: {e}")
            return False

    # ── 一键维护完成后的简短报告（新增了什么 / 删除了什么 / 多大）──────────
    def _on_maintenance_daily_finished(self, r):
        """start_data_maintenance 的日线完成回调（主线程）：日志 + 报告记账。"""
        self._log(
            "[维护] 一键维护完成" +
            (f", 成功: {r.get('downloaded', 0)}" if r.get("downloaded", 0) >= 0 else "") +
            (f", 失败: {r.get('failed', 0)}" if r.get("failed", 0) else "")
        )
        self._note_maint_daily(r)

    def _on_bg_minute_finished(self, r):
        """后台分钟线下载完成（主线程）：格式化日志 + 维护报告记账。"""
        try:
            from ui.data_dialog import _format_minute_finished
            self._log(_format_minute_finished(r))
        except Exception:
            pass
        self._note_maint_minute(r)

    def _begin_maint_report(self, data_dir=""):
        """维护开始时记下时间与数据目录体积，完成时用来对比「增加了多大」。"""
        try:
            from ui.maintenance_report import dir_size_bytes
            dd = data_dir or self._tdx_path
            self._maint_report_ctx = {
                "t0": time.monotonic(),
                "data_dir": dd,
                "size0": dir_size_bytes(dd),
                "daily": None,
                "minute": None,
                "minute_expected": bool(self._settings.value(
                    "task/minute_download/enabled", False, type=bool)),
            }
        except Exception:
            self._maint_report_ctx = None

    def _note_maint_daily(self, result):
        ctx = getattr(self, "_maint_report_ctx", None)
        if ctx is None:
            return
        ctx["daily"] = result or {}
        if not ctx.get("minute_expected"):
            self._finish_maint_report()

    def _note_maint_minute(self, result):
        ctx = getattr(self, "_maint_report_ctx", None)
        if ctx is None:
            return
        ctx["minute"] = result or {}
        self._finish_maint_report()

    def _finish_maint_report(self):
        ctx = getattr(self, "_maint_report_ctx", None)
        if not ctx:
            return
        self._maint_report_ctx = None
        try:
            from ui.maintenance_report import build_maintenance_report, dir_size_bytes
            ctx["elapsed"] = time.monotonic() - float(ctx.get("t0") or time.monotonic())
            ctx["size1"] = dir_size_bytes(ctx.get("data_dir") or self._tdx_path)
            text = build_maintenance_report(ctx)
            self._last_maint_report = text
            self._log("[维护报告]")
            for ln in text.splitlines()[1:]:
                self._log("  " + ln)
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.information(self, "数据维护完成", text)
        except Exception as e:
            self._log(f"[维护报告] 生成失败: {e}")

    def _heavy_task_running(self) -> bool:
        """是否有重任务（下载/分钟线/扫描/预筛选/分析/修复）在跑。

        成交排行的自动刷新要用它让路：一轮要读全市场日线（5000+ 文件），
        与下载/扫描并发时慢机会互相抢磁盘，表现成「界面整体变卡」。
        """
        try:
            return any(t.get("kind") in self._TASK_GATED_KINDS
                       for t in self._task_registry.active())
        except Exception:
            return False

    def _track_task(self, name, kind="general", weight=1, thread=None):
        """把后台线程登记进任务注册表；finished 后自动注销（幂等）。

        所有长任务统一经此登记，退出保护/看门狗/并发门控共用同一账本。
        """
        token = self._task_registry.try_acquire(
            name, kind=kind, weight=weight, thread=thread,
            budget=self._TASK_BUDGET, gated_kinds=self._TASK_GATED_KINDS)
        if token is None:
            return None
        try:
            thread._reg_token = token
            thread._task_name = name
            thread.finished.connect(self._on_task_finished, Qt.QueuedConnection)
            # 进度/日志信号 → 刷新心跳（看门狗据此判活，不误杀有活动任务）
            for sig_name in ("sig_progress", "sig_log", "sig_heartbeat"):
                sig = getattr(thread, sig_name, None)
                if sig is not None:
                    sig.connect(self._on_task_heartbeat, Qt.QueuedConnection)
            # SafeWorker 未捕获异常 → 状态栏可见（不重复捕获内部 try/except）
            sig = getattr(thread, "sig_error", None)
            if sig is not None:
                sig.connect(self._on_worker_error, Qt.QueuedConnection)
        except Exception:
            pass
        return token

    def _on_task_finished(self):
        """任务线程结束后的统一注销（sender 读回 token，幂等）。"""
        th = self.sender()
        token = getattr(th, "_reg_token", None) if th is not None else None
        if token is not None:
            self._task_registry.unregister(token)
            wd = getattr(self, "_watchdog", None)
            if wd is not None:
                wd.forget(token)

    def _on_worker_error(self, msg):
        """SafeWorker 兜底异常 → 状态栏提示 + 日志（任务不再静默失败）。"""
        th = self.sender()
        name = getattr(th, "_task_name", "后台任务") if th is not None else "后台任务"
        self._log(f"[任务] {name} 失败: {msg}")
        self._status.showMessage(f"{name} 失败: {msg}")

    def _on_task_heartbeat(self, *args):
        """任意进度/日志信号到达 → 刷新对应任务心跳（看门狗据此判活）。"""
        th = self.sender()
        token = getattr(th, "_reg_token", None) if th is not None else None
        if token is not None:
            self._task_registry.heartbeat(token)

    def _init_watchdog(self):
        """启动看门狗：30s 一次扫描注册表心跳，无活动任务按类型降级/中止/提示。"""
        self._watchdog = TaskWatchdog(self._task_registry)
        self._watchdog_timer = QTimer(self)
        self._watchdog_timer.timeout.connect(self._watchdog_tick)
        self._watchdog_timer.start(30000)

    def _watchdog_tick(self):
        """看门狗周期动作：下载/分钟线无活动降级→中止；扫描/分析只提示。"""
        for token, name, kind, action in self._watchdog.check():
            entry = next((t for t in self._task_registry.active()
                          if t["token"] == token), None)
            targets = self._watchdog_targets(entry, kind)
            if action == "degrade":
                degraded = False
                for obj in targets:
                    fn = getattr(obj, "halve_workers", None)
                    if fn is None:
                        continue
                    try:
                        if fn():
                            degraded = True
                    except Exception as e:
                        self._log(f"[看门狗] {name} 降级失败: {e}")
                if degraded:
                    self._log(f"[看门狗] {name} 长时间无活动，并发已减半（仍无活动将中止）")
                    self._status.showMessage(f"看门狗: {name} 长时间无活动，已降级")
            elif action == "abort":
                for obj in targets:
                    fn = getattr(obj, "abort", None)
                    if fn is None:
                        continue
                    try:
                        fn()
                    except Exception as e:
                        self._log(f"[看门狗] {name} 中止失败: {e}")
                self._log(f"[看门狗] {name} 持续无活动，已中止")
                self._status.showMessage(f"看门狗: {name} 持续无活动，已中止")
            elif action == "warn":
                self._log(f"[看门狗] {name} 疑似卡住（无活动超过阈值），可手动取消")
                self._status.showMessage(f"看门狗: {name} 疑似卡住，可手动取消")

    def _watchdog_targets(self, entry, kind):
        """看门狗动作目标：优先注册表里的线程（UI worker），否则调度器引擎。

        只在任务确由调度器引擎执行（无线程登记）时才操作调度器引擎，
        避免对空闲引擎误 abort 影响后续下载。
        """
        targets = []
        th = entry.get("thread") if entry else None
        if th is not None:
            targets.append(th)
            eng = getattr(th, "_engine", None)
            if eng is not None:
                targets.append(eng)
        sched = getattr(self, "scheduler", None)
        if sched is not None and th is None:
            if kind == "download" and getattr(sched, "downloader", None) is not None:
                targets.append(sched.downloader)
            elif kind == "minute_download":
                eng = getattr(sched, "minute_downloader", None)
                if eng is not None:
                    targets.append(eng)
        return targets

    def _init_stall_watchdog(self):
        """主线程卡顿记录：1s 心跳 + 独立 daemon 线程 5s 检测，只记录不自动恢复。

        心跳与检测统一用 time.monotonic()：不受系统改时间/NTP 影响；再叠加
        is_suspend_gap() 识别“整机休眠/进程挂起”，避免睡醒后被误报成卡顿。
        """
        self._ui_last_tick = time.monotonic()
        self.sig_stall_warn.connect(self._on_stall_warn)
        self._stall_timer = QTimer(self)
        self._stall_timer.timeout.connect(self._stall_tick)
        self._stall_timer.start(1000)
        self._stall_monitor = threading.Thread(target=self._stall_monitor_loop, daemon=True)
        self._stall_monitor.start()

    def _stall_tick(self):
        """主线程事件循环存活 → 刷新心跳（卡死时此回调不会执行）。"""
        self._ui_last_tick = time.monotonic()

    def _stall_monitor_loop(self):
        """daemon 线程：5s 检查一次主线程心跳，超 10s 未刷新则记录现场。

        监控线程自身节拍被拉长且期间几乎不耗 CPU（整机休眠/进程挂起）时，只记一条
        说明并重置心跳基准，不当作卡顿上报。
        """
        last_warn = 0.0
        prev_mono = time.monotonic()
        prev_cpu = time.process_time()
        while True:
            time.sleep(POLL_INTERVAL_S)
            try:
                now_mono = time.monotonic()
                cpu_now = time.process_time()
                loop_gap = now_mono - prev_mono
                cpu_gap = cpu_now - prev_cpu
                prev_mono, prev_cpu = now_mono, cpu_now
                if is_suspend_gap(loop_gap, cpu_gap, POLL_INTERVAL_S):
                    # 整机休眠/进程挂起：主线程心跳断档不是程序卡死，重置基准即可
                    self._ui_last_tick = now_mono
                    self.sig_log.emit(
                        "[卡顿] 检测到系统休眠/进程挂起（监控停摆 %.0fs），"
                        "已跳过本轮卡顿判定并重置心跳" % loop_gap)
                    # 睡过 15:30/15:35 的定时点（迟到 >300s 会被 APScheduler 丢弃）
                    # 就在这里补一次数据缺口检查；并顺带检测一次数据源（信号回主线程）
                    self._notify_data_gap_after_suspend()
                    self.sig_resume_detect.emit()
                    continue
                if (is_stalled(self._ui_last_tick, now_mono, 10.0)
                        and now_mono - last_warn > 60):
                    last_warn = now_mono
                    self.sig_log.emit("[卡顿] 界面疑似卡顿（>10s 未响应），已记录现场")
                    stack = capture_main_thread_stack()
                    if stack:
                        self.sig_log.emit("[卡顿] 主线程堆栈:\n" + stack)
                    self.sig_stall_warn.emit("界面疑似卡顿，已记录现场")
            except Exception:
                pass

    def _on_stall_warn(self, msg):
        self._status.showMessage(f"看门狗: {msg}")

    def _notify_data_gap_after_suspend(self):
        """休眠/挂起恢复：后台报告一次数据缺口（不让扫描占住主线程）。

        只登记缺口，真正的补偿仍走调度器的探测时间窗（15:35~次日 08:30）：
        盘中唤醒不会补历史日线，也不会把过期 P 日写成空档归档。
        """
        sched = getattr(self, "scheduler", None)
        if sched is None or not hasattr(sched, "notify_data_gap"):
            return
        self.sig_log.emit("[数据自愈] 检测到休眠恢复，后台检查数据缺口...")

        def _check():
            try:
                sched.notify_data_gap("missed_schedule")
            except Exception as e:
                self.sig_log.emit(f"[数据自愈] 休眠恢复检查异常: {e}")

        threading.Thread(target=_check, daemon=True).start()

    def _wait_background_threads(self, timeout_ms=20000):
        """退出前等待所有后台 QThread 结束。

        不等待就直接退出时，PyQt 析构 QThread 对象但线程仍在运行，Qt 会
        qFatal("QThread: Destroyed while thread is still running") 触发
        abort（Windows 退出码 0xC0000409）。等待是唯一安全的关闭方式。
        先遍历任务注册表（统一账本），再兜底遍历硬编码属性列表防遗漏；
        这里使用一个全局 deadline，避免多个线程各自等 20 秒造成退出时间叠加。
        """
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        # 先请求取消可取消的长任务（本月扫描按日边界退出）
        ev = getattr(self, "_analysis_month_cancel_event", None)
        if ev is not None:
            ev.set()
        self._task_registry.reap_zombies(timeout=0)  # 清掉已死残留注册
        seen = set()
        leftover = []
        for item in self._task_registry.active():
            th = item.get("thread")
            if th is None or id(th) in seen:
                continue
            seen.add(id(th))
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if not self._wait_one_thread(th, remaining_ms):
                leftover.append(item.get("name", str(th)))
        # 兼容兜底：硬编码属性列表（新线程必须登记，此处防遗漏）
        for attr in ("_holiday_thread", "_l1_warm_thread", "_download_worker",
                     "_worker", "_intraday_worker", "_analysis_scan_thread",
                     "_analysis_month_thread", "_prescreen_worker", "_status_worker",
                     "_bg_downloader", "_bg_minute_downloader",
                     "_bg_repair_worker", "_fg_build_worker", "_kline_worker",
                     "_kline_rt_worker", "_fwd_worker", "_rt_overlay_worker"):
            th = getattr(self, attr, None)
            if th is not None and id(th) not in seen:
                seen.add(id(th))
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                if not self._wait_one_thread(th, remaining_ms):
                    leftover.append(attr)
        if leftover:
            self._log(f"[退出] 以下任务未在时限内退出: {'、'.join(leftover)}")

    def _wait_one_thread(self, th, timeout_ms):
        """发起中断 + 有界等待单个后台线程；超时返回 False。"""
        try:
            if not th.isRunning():
                return True
            if hasattr(th, "abort"):
                try:
                    th.abort()
                except Exception:
                    pass
            if hasattr(th, "requestInterruption"):
                try:
                    th.requestInterruption()
                except Exception:
                    pass
            return th.wait(timeout_ms)
        except Exception:
            return True

    def _quit_app(self):
        """托盘菜单退出：隐藏界面后由后台清理线程有界退出，避免阻塞 GUI。"""
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        # 拖动去抖可能还没写盘，退出前先落盘，避免托盘退出丢分栏布局
        self._save_splitter_state()
        self._settings.sync()
        tray = getattr(self, "_tray", None)
        if tray is not None:
            tray.hide()
        self.hide()
        self._log("[退出] 正在后台清理并退出...")
        worker = _ExitCleanupWorker(self)
        worker.finished.connect(self._on_exit_cleanup_finished)
        self._exit_worker = worker
        worker.start()

    def _do_exit_cleanup(self):
        """后台线程执行：停调度器、等待任务与线程、释放 L1 进程池。"""
        if getattr(self, "scheduler", None) is not None:
            self.scheduler.stop()
            try:
                self.scheduler.wait_tasks(4)
            except Exception:
                pass
        self._wait_background_threads(timeout_ms=6000)
        try:
            self.scanner.shutdown_l1_pool()
        except Exception:
            pass

    def _on_exit_cleanup_finished(self):
        """清理线程结束后真正退出 Qt 事件循环。"""
        from PyQt5.QtWidgets import QApplication
        QApplication.instance().quit()

    def closeEvent(self, event):
        # 收起日历弹窗并移除应用级过滤：避免窗口销毁后过滤悬空导致原生崩溃
        self._hide_cal_popup()
        self._remove_cal_popup_filter()
        panel = getattr(self, "_minute_panel", None)
        if panel is not None and hasattr(panel, "stop"):
            panel.stop()
        from PyQt5.QtWidgets import QSystemTrayIcon
        self._save_splitter_state()
        if hasattr(self, "_scan_table"):
            widths = [self._scan_table.columnWidth(c) for c in range(self._scan_table.columnCount())]
            self._settings.setValue(self._SCAN_COL_WIDTHS_KEY, widths)
        if getattr(self, "_tray", None) is not None:
            # 挂起: 隐藏到托盘, 后台任务继续
            event.ignore()
            self.hide()
            self._tray.showMessage(
                APP_NAME, "已在后台运行，定时任务继续执行",
                QSystemTrayIcon.Information, 3000,
            )
        else:
            # 托盘不可用 → 关闭即真正退出：停调度器+等任务，再等后台线程、关 L1 池
            if getattr(self, "scheduler", None) is not None:
                self.scheduler.stop()
                try:
                    self.scheduler.wait_tasks(20)
                except Exception:
                    pass
            self._wait_background_threads()
            try:
                self.scanner.shutdown_l1_pool()
            except Exception:
                pass
            super().closeEvent(event)

    def _scanner_adj_mode(self) -> str:
        """读取UI复权设置，转 scanner 口径(qfq/hfq/none)。"""
        adj = get_setting(self._settings, "adj_mode")
        return {"前复权": "qfq", "后复权": "hfq", "不复权": "none"}.get(adj, "qfq")


    def _init_provider(self, tdx_path):
        ds = get_setting(self._settings, "data_source")
        if ds in ("MiniQmt", "PyTdx", "Mootdx"):
            old = ds
            ds = "Eltdx"
            self._settings.setValue("data_source", ds)
            self._log(f"[数据源] {old} 标准通道已弃用，自动迁移到 Eltdx")
        if ds == "Eltdx":   self.provider = EltdxProvider(tdx_path)
        elif ds == "TDX":   self.provider = TdxProvider(tdx_path)
        else:               self.provider = EltdxProvider(tdx_path)
        self._refresh_source_label()

    def _refresh_source_label(self):
        """信号源区顶部「当前数据源」标注，跟随 provider 切换。"""
        lbl = getattr(self, "_src_current_label", None)
        if lbl is None:
            return
        name = type(self.provider).__name__ if getattr(self, "provider", None) else ""
        lbl.setText(f"当前数据源：{name}")

    def _load_strategies(self):
        """Load strategies from top-level .py and subdirectory strategy.py files."""
        importlib.invalidate_caches()
        for stale in list(sys.modules.keys()):
            if stale.startswith("strategies.") and not stale.endswith(".__init__"):
                del sys.modules[stale]
        self._strategies = {}
        strat_dir = Path(str(STRATEGY_DIR))
        if not strat_dir.exists():
            print("[Strategy] strategies/ directory not found")
            return
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(strat_dir)
        candidates = []
        for f in sorted(strat_dir.glob("*.py")):
            if not f.name.startswith("_") and f.name != "__init__.py":
                candidates.append(f)
        for sub in sorted(strat_dir.glob("*/strategy.py")):
            candidates.append(sub)
        for f in candidates:
            try:
                mod_name = f.stem
                if f.parent != strat_dir:
                    mod_name = f.parent.name
                cls, scorer = mgr.load_strategy(mod_name)
                if cls is None:
                    continue
                inst = cls()
                inst.scorer = scorer
                sname = getattr(inst, "name", mod_name)
                # 应用已保存的策略参数覆盖
                if self._apply_saved_strategy_params(inst):
                    print(f"[Strategy] {sname}: 参数覆盖已按当前定义同步")
                self._strategies[sname] = inst
                scenes = getattr(cls, "scenes", [])
                sparams = getattr(cls, "params", {})
                if scenes:
                    print(f"[Strategy] {sname}: scenes={scenes}, params={len(sparams)}")
            except Exception as e:
                print(f"[Strategy] skip {f}: {e}")
        if not self._strategies:
            print("[Strategy] 未找到任何策略，请检查 strategies/ 目录")
        saved = self._settings.value("strategy_name", "")
        keys = list(self._strategies.keys())
        self._current_strategy = self._strategies.get(saved, self._strategies[keys[0]] if keys else None)

    def _reload_analysis_strategy(self, sname):
        """仅重载分析面板当前策略实例，不修改调度器里的预筛选/盘中/推送对象。"""
        if not sname:
            return None
        strat_dir = Path(str(STRATEGY_DIR))
        folder = strat_dir / sname
        top_file = strat_dir / (sname + ".py")
        if folder.is_dir() and (folder / "strategy.py").is_file():
            mod_name = sname
        elif top_file.is_file():
            mod_name = sname
        else:
            return None
        try:
            importlib.invalidate_caches()
            for stale in list(sys.modules.keys()):
                if stale in (mod_name, f"{mod_name}_scorer", f"strategies.{mod_name}"):
                    del sys.modules[stale]
            from engine.strategy_manager import StrategyManager
            mgr = StrategyManager(strat_dir)
            cls, scorer = mgr.load_strategy(mod_name)
            if cls is None:
                return None
            inst = cls()
            inst.scorer = scorer
            new_name = getattr(inst, "name", mod_name)
            if self._apply_saved_strategy_params(inst):
                self._log(f"[分析] 策略参数覆盖已按当前定义同步: {new_name}")
            self._strategies[new_name] = inst
            if getattr(self, "_current_strategy", None) is not None and getattr(self._current_strategy, "name", "") == sname:
                self._current_strategy = inst
            self._log(f"[分析] 已重新加载策略: {new_name}")
            return inst
        except Exception as e:
            self._log(f"[分析] 重新加载策略 {sname} 失败: {e}")
            return None

    def _apply_saved_strategy_params(self, strategy) -> bool:
        """把 QSettings 保存的参数覆盖应用到策略实例；过期键清理、键集对齐。

        旧版本写入的覆盖可能与当前 params 定义不一致（含废弃键或漏新键），
        这里按当前定义补齐并回写设置，避免“没改策略参数却变了参数”的假象。
        返回是否发生过同步（即回写设置）。
        """
        sname = getattr(strategy, "name", "")
        params = getattr(strategy, "params", None)
        if not sname or not isinstance(params, dict) or not params:
            return False
        raw = self._settings.value("strategy_params/" + sname)
        if not raw:
            return False
        try:
            overrides = json.loads(raw)
        except Exception:
            return False
        if not isinstance(overrides, dict):
            return False
        cleaned = {k: v for k, v in overrides.items() if k in params}
        if set(cleaned) == set(params):
            for k, v in cleaned.items():
                info = params.get(k)
                if isinstance(info, dict) and "value" in info:
                    info["value"] = v
            return False
        # 键集不一致 → 新键沿用文件默认、废弃键丢弃，并回写设置
        merged = {}
        for k, info in params.items():
            if isinstance(info, dict) and "value" in info:
                merged[k] = cleaned.get(k, info["value"])
                info["value"] = merged[k]
        self._settings.setValue(
            "strategy_params/" + sname,
            json.dumps(merged, ensure_ascii=False))
        return True

    def _analysis_strategy_hash(self, strategy, legacy=False) -> str:
        """按策略源码、打分器与当前有效参数生成指纹，用于判断归档是否由同一策略生成。

        legacy=False（默认）先对源码做规范化（统一换行、去 BOM/行尾空白），
        避免纯格式改动（CRLF/LF、尾随空格）被误判为策略变更；legacy=True
        保留旧的“源码原始字节”口径，仅供与历史归档比对时兼容。
        """
        try:
            h = hashlib.sha256()
            name = getattr(strategy, "name", "")
            if not name:
                return ""
            strat_dir = Path(str(STRATEGY_DIR))
            folder = strat_dir / name
            top_file = strat_dir / (name + ".py")
            if folder.is_dir() and (folder / "strategy.py").is_file():
                code_path = folder / "strategy.py"
                scorer_path = folder / "scorer.py"
            elif top_file.is_file():
                code_path = top_file
                scorer_path = None
            else:
                code_path = None
                scorer_path = None
            if code_path and code_path.exists():
                h.update(b"strategy:")
                h.update(self._fingerprint_source_bytes(code_path, legacy))
            if scorer_path and scorer_path.exists():
                h.update(b"scorer:")
                h.update(self._fingerprint_source_bytes(scorer_path, legacy))
            params = getattr(strategy, "params", {}) or {}
            try:
                effective = {
                    k: (v.get("value") if isinstance(v, dict) else v)
                    for k, v in sorted(params.items())
                }
                h.update(b"params:")
                h.update(json.dumps(effective, sort_keys=True, ensure_ascii=False).encode("utf-8"))
            except Exception:
                pass
            return h.hexdigest()
        except Exception:
            return ""

    def _analysis_strategy_hash_legacy(self, strategy) -> str:
        """旧口径指纹（源码原始字节），用于兼容历史归档的比对。"""
        return self._analysis_strategy_hash(strategy, legacy=True)

    @staticmethod
    def _fingerprint_source_bytes(path, legacy):
        """读取策略源码字节；legacy=False 时先规范化换行/BOM/行尾空白。"""
        raw = Path(path).read_bytes()
        if legacy:
            return raw
        try:
            text = raw.decode("utf-8-sig", errors="surrogateescape")
        except Exception:
            return raw
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = [ln.rstrip() for ln in text.split("\n")]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines).encode("utf-8", errors="surrogateescape")

    def _analysis_month_inconsistent_dates(self, sname, year, month, strategy) -> dict:
        """本月已有分析归档中与当前策略指纹不一致的日期 -> {YYYYMMDD: scanned_at}。

        兼容旧口径：归档指纹等于“规范化指纹”或“旧原始字节指纹”之一即视为一致，
        避免功能升级后把历史上正常扫描的结果误判为策略变更。
        """
        if not sname:
            return {}
        current = self._analysis_strategy_hash(strategy)
        if not current:
            return {}
        legacy = self._analysis_strategy_hash_legacy(strategy)
        from engine.history_archive import list_dates_with_analysis_records, load_analysis_meta
        prefix = f"{year}{month:02d}"
        dates = [d for d in list_dates_with_analysis_records(self._analysis_base_dir, sname)
                 if d.startswith(prefix)]
        inconsistent = {}
        for ds in dates:
            meta = load_analysis_meta(self._analysis_base_dir, sname, ds)
            old_hash = meta.get("strategy_hash", "")
            if not old_hash or (old_hash != current and old_hash != legacy):
                inconsistent[ds] = meta.get("scanned_at", "") or ""
        return inconsistent

    def _rebind_fg_engine(self):
        """FG 引擎日志回调经 sig_log 回主线程（引擎在工作线程计算时也可安全调用）。

        【特殊备注：可回滚·贪恐V2】此处顺带重建 V2 引擎与门面：本方法正好在
        「启动」与「设置里换数据源」两处被调用，而 V2 用的 provider / 数据目录
        必须跟着换，否则盘中会去旧目录取数。
        """
        self.fg_engine.on_log = self.sig_log.emit
        self._rebind_emotion_engine()

    def _rebind_emotion_engine(self):
        """（重）建贪恐 V2 引擎与门面；构建失败只记日志，界面回退 V1 显示。

        回退：删掉本方法与 _rebind_fg_engine 里的那一行调用即可（V1 完全不受影响）。
        """
        try:
            from engine.emotion import EmotionEngine
            from engine.emotion.service import EmotionService
            self.emotion_engine = EmotionEngine(self.provider, tdx_path=self._tdx_path)
            self.emotion_service = EmotionService(
                self.emotion_engine, provider=self.provider, tdx_path=self._tdx_path,
                log=self.sig_log.emit, quotes_fetcher=self._fetch_emotion_quotes)
        except Exception as e:
            self.emotion_engine = None
            self.emotion_service = None
            self._log(f"[贪恐V2] 初始化失败（界面与推送回退 V1）: {e}")

    def _fetch_emotion_quotes(self, codes):
        """盘中 V2 的实时行情取数：按来源直取，**不沿用 V1 的 3s 预算链**。

        【为什么不复用 V1 那条链】全市场 5154 只实测 Mootdx 4.69s / PyTdx 4.17s，而 V1 的
        REALTIME_BUDGET_S 只有 3.0s —— 走它**每次都会超时**，盘中永远拿不到实时行情，
        推送与中栏会一直退回上一交易日的收盘值（V2 的核心承诺就落空了）。
        本方法只在后台线程里被调用（IntradayCache 预热线程 / EmotionWorker），
        所以按来源顺序直取、单个来源最多等 INTRADAY_QUOTES_BUDGET_S 秒是安全的；
        全都不行再退 V1 的带预算链（慢网/来源异常时至少别完全空手）。
        """
        from engine.emotion import config as _emo_config
        from engine.fear_greed import _call_with_budget
        budget = float(_emo_config.INTRADAY_QUOTES_BUDGET_S)
        providers = [self.provider] + list(
            getattr(getattr(self, "fg_engine", None), "_fallback_providers", None) or [])
        for provider in providers:
            if not getattr(provider, "supports_realtime", lambda: False)():
                continue
            quotes, finished = _call_with_budget(
                provider.get_realtime_quotes, (codes,), budget)
            if quotes:
                return quotes
            if not finished:
                self._log("[贪恐V2] 实时行情 %s 超时 %.0fs，换下一个来源"
                          % (type(provider).__name__, budget))
        getter = getattr(getattr(self, "fg_engine", None), "_get_realtime_quotes", None)
        if callable(getter):
            try:
                return getter(codes) or {}
            except Exception:
                pass
        return {}

    def start_fg_history_build(self, start_date, end_date, done_cb=None):
        worker = getattr(self, "_fg_build_worker", None)
        if worker is not None and worker.isRunning():
            return None
        from ui.fg_trend_dialog import FGHistoryWorker
        worker = FGHistoryWorker(self.fg_engine, start_date, end_date, parent=self)
        worker.sig_log.connect(self._log)
        if done_cb is not None:
            worker.finished.connect(done_cb)
        worker.finished.connect(self._on_fg_build_worker_finished)
        self._fg_build_worker = worker
        self._log(f"开始补建贪恐历史: {start_date} ~ {end_date}")
        worker.start()
        return worker

    def stop_fg_history_build(self):
        worker = getattr(self, "_fg_build_worker", None)
        if worker is not None and worker.isRunning():
            worker.request_stop()

    def _on_fg_build_worker_finished(self):
        worker = getattr(self, "_fg_build_worker", None)
        if worker is not None and not worker.isRunning():
            self._fg_build_worker = None

    def _wire_pusher_images(self):
        """把图片上传服务与K线出图器接入推送引擎（所有推送入口共用）。

        需要：推送通知里配了渠道 token + pushplus 图片服务 secretKey（会员）。
        缺任一条件则不配图（推送照常发纯文字），不影响推送本身。
        出图走 GDI 离屏绘制，无 Qt 依赖，可直接在推送线程运行。
        """
        s = self._settings
        enabled = get_setting(s, "push_image_enabled")
        secret = str(s.value("pushplus_image_secret", "") or "").strip()
        token = ""
        try:
            tokens = json.loads(s.value("pushplus_tokens", "") or "[]")
            for t in tokens:
                if isinstance(t, dict) and str(t.get("token", "")).strip():
                    token = str(t["token"]).strip()
                    break
        except Exception:
            token = ""
        host = PushPlusImageHost(token, secret) if (enabled and token and secret) else None
        renderer = draw_push_kline_png if push_chart_available() else None
        # 不满足配图条件时提示一次（状态变化才重发），避免重建调度器重复刷屏
        notice = ""
        if enabled and token:
            if not secret:
                notice = "缺少 pushplus 图片服务 secretKey（设置→推送通知）"
            elif renderer is None:
                notice = "当前环境不支持离屏出图"
        if notice and getattr(self, "_push_image_notice", None) != notice:
            self._log("[推送] K线配图未启用：" + notice)
        self._push_image_notice = notice
        self.scheduler.set_pusher_charts(host, renderer, enabled)

    def _init_scheduler(self):
        old = getattr(self, "scheduler", None)
        if old is None:
            # 打开应用时默认启动定时调度，并同步启用标记
            was_running = True
            self._settings.setValue("arch/enabled", True)
        else:
            # 运行时重建：保留当前运行状态
            was_running = old.is_running or self._settings.value("arch/enabled", True, type=bool)
            old.stop()
        self.scheduler = TaskScheduler(self.scanner, self._current_strategy, self.provider, data_dir=self._tdx_path, registry=self._task_registry)
        # 任务配置页保存的时间必须回灌调度器；否则界面显示 16:05，Cron 仍按默认 15:30。
        self.scheduler.set_data_sync_time(
            self._settings.value("task/data_sync/hour", 15, type=int),
            self._settings.value("task/data_sync/minute", 30, type=int))
        self.scheduler.set_post_market_time(
            self._settings.value("task/post_market/hour", 15, type=int),
            self._settings.value("task/post_market/minute", 35, type=int))
        # 推送渠道 token：从设置加载进调度器 pusher（否则推送永远被跳过）
        self.scheduler.set_pusher_tokens(self._settings.value("pushplus_tokens", ""))
        self.scheduler.set_fg_engine(self.fg_engine)
        # 【特殊备注：可回滚·贪恐V2】推送顶部的贪恐行改用 V2 当日值（不注入则保持 V1）
        self.scheduler.set_emotion_engine(getattr(self, "emotion_service", None))
        self._wire_pusher_images()
        # 回调经 Qt 信号回主线程，避免工作线程直调 Qt 控件
        self.scheduler.on_log = self.sig_log.emit
        self._post_market_signals = []
        self.scheduler.on_signals = self.sig_sched_signals.emit
        self.scheduler.on_status = self.sig_sched_status.emit
        self._sync_scheduler_filters()
        self.scheduler.on_data_sync_done = self.sig_data_sync_done.emit
        # 第 4 批：分钟线让路钩子——推送优先时中断/补跑 UI 后台分钟线线程
        self.scheduler.minute_abort_hook = self._abort_bg_minute_download
        self.scheduler.minute_resume_hook = self._resume_bg_minute_download
        if was_running:
            self.scheduler.start()

    def _sync_scheduler_filters(self):
        """同步选股范围和分时段策略到定时调度器。"""
        if not self.scheduler:
            return
        prefixes = self._build_prefixes()
        self.scheduler.set_prefixes(prefixes)
        exclude_st = not get_setting(self._settings, "inc_st")
        exclude_xst = not get_setting(self._settings, "inc_xst")
        self.scheduler.set_st_filter(exclude_st, exclude_xst)
        # 同步每个任务的策略
        for task_id in ["data_sync", "post_market", "intraday_scan", "intraday_push"]:
            sname = self._settings.value(f"task/{task_id}/strategy", "")
            if sname and sname in self._strategies:
                self.scheduler.set_task_strategy(task_id, sname)
                self.scheduler.strategy = self._strategies[sname]
        self.scheduler.set_strategies(self._strategies)

    def _init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # 左列：左面板 + 状态区
        self._left_v_splitter = QSplitter(Qt.Vertical)
        self._left_v_splitter.addWidget(self._build_left_panel())
        self._status_area = QTextEdit()
        self._status_area.setReadOnly(True)
        self._status_area.setVisible(False)   # 旧的 策略/数据源/数据日期 文本框已删除（不再占位）
        self._left_v_splitter.setStretchFactor(0, 3)
        self._left_v_splitter.setStretchFactor(1, 1)

        # 中列：扫描面板 + 底部共享面板（自选）
        self._center_v_splitter = QSplitter(Qt.Vertical)
        self._center_v_splitter.addWidget(self._build_center_panel())
        self._wl_table = self._build_wl_table()
        self._bottom_stack = QStackedWidget()
        self._bottom_stack.addWidget(self._wl_table)
        self._bottom_stack.setCurrentWidget(self._wl_table)
        self._center_v_splitter.addWidget(self._bottom_stack)
        self._center_v_splitter.setStretchFactor(0, 3)
        self._center_v_splitter.setStretchFactor(1, 1)
        self._center_v_splitter.setSizes([1, 0])

        # 每日推送：覆盖中间栏的弹层（不再占底部割裂空间）
        self._daily_push_panel = DailyPushPanel(self)
        self._daily_push_panel.close_requested.connect(
            lambda: self._show_bottom_panel(None))
        self._center_container = QWidget()
        self._center_overlay_stack = QStackedLayout(self._center_container)
        self._center_overlay_stack.addWidget(self._center_v_splitter)
        self._center_overlay_stack.addWidget(self._daily_push_panel)
        self._center_overlay_stack.setCurrentWidget(self._center_v_splitter)

        # 日志区
        self._log_area = QTextEdit()
        self._log_area.setReadOnly(True)
        self._log_area.setPlaceholderText("操作日志...")
        # 日志区上限 5000 行, 超出自动丢弃最早记录, 防止长时间后台运行内存持续增长
        self._log_area.document().setMaximumBlockCount(5000)

        # Right column: K-line + log/minute switch area
        self._right_bottom_stack = QStackedWidget()
        self._right_bottom_stack.addWidget(self._log_area)
        self._minute_panel = None
        self._right_v_splitter = QSplitter(Qt.Vertical)
        self._right_v_splitter.addWidget(self._build_right_panel())
        self._right_v_splitter.addWidget(self._right_bottom_stack)
        self._right_v_splitter.setStretchFactor(0, 3)
        self._right_v_splitter.setStretchFactor(1, 1)

        # 三列水平分割：左(2) | 中(5) | 右(3)
        self._main_h_splitter = QSplitter(Qt.Horizontal)
        self._main_h_splitter.addWidget(self._left_v_splitter)
        self._main_h_splitter.addWidget(self._center_container)
        self._main_h_splitter.addWidget(self._right_v_splitter)
        self._main_h_splitter.setStretchFactor(0, 2)
        self._main_h_splitter.setStretchFactor(1, 5)
        self._main_h_splitter.setStretchFactor(2, 3)
        # 左栏保留「拖到最左即收起」的小屏让位能力；配合内容宽度下限，
        # 拖动时要么完全收起(0)、要么不小于内容宽度，不会停在半遮的宽度上
        self._main_h_splitter.setCollapsible(0, True)
        self._main_h_splitter.setCollapsible(1, False)
        self._main_h_splitter.setCollapsible(2, False)

        root.addWidget(self._main_h_splitter)
        self._install_pane_floors()

        self._left_v_splitter.splitterMoved.connect(self._on_left_v_moved)
        self._center_v_splitter.splitterMoved.connect(self._on_center_v_moved)
        self._right_v_splitter.splitterMoved.connect(self._on_right_v_moved)
        self._main_h_splitter.splitterMoved.connect(self._on_main_h_splitter_moved)

        # 删除最底部全宽状态行（曾显示「就绪 / 分析模式 — …」）：状态统一放左上「状态」框。
        # 保留 _status 对象仅用于兼容既有 showMessage 调用；不安装到窗口，不占一行。
        self._status = QStatusBar(self)
        self._status.hide()


    # ── 左栏紧凑控件 QSS（构造期与换肤期共用）──
    def _left_btn_qss(self, tp, variant="compact", fs_pct=None):
        bg = tp["surface_raised"]; fg = tp["text"]; bd = tp["border"]
        hov = tp["hover"]; foc = tp["focus"]; rad = theme_tokens.RADIUS
        if variant == "primary":
            q = (f"QPushButton {{ background: {tp['selected']}; color: {tp['on_primary']};"
                 f" border: 1px solid {foc}; border-radius: {rad}px; padding: 0 14px;"
                 f" font-size: 14px; font-weight: bold; }}"
                 f"QPushButton:hover {{ background: {tp['info_hover']}; }}")
        elif variant == "prominent":
            q = (f"QPushButton {{ background: {bg}; color: {fg};"
                 f" border: 1px solid {tp['border_strong']}; border-radius: {rad}px;"
                 f" padding: 0 12px; font-size: 14px; font-weight: bold; }}"
                 f"QPushButton:hover {{ background: {hov}; border-color: {foc}; }}")
        elif variant == "sched_on":
            q = (f"QPushButton {{ background: {tp['selected']}; color: {tp['on_primary']};"
                 f" border: 1px solid {foc}; border-radius: {rad}px; padding: 0 12px;"
                 f" font-size: 14px; font-weight: bold; }}"
                 f"QPushButton:hover {{ background: {tp['info_hover']}; }}")
        elif variant == "sched_off":
            q = (f"QPushButton {{ background: {tp['warn']}; color: {tp['on_primary']};"
                 f" border: 1px solid {tp['warn']}; border-radius: {rad}px; padding: 0 12px;"
                 f" font-size: 14px; font-weight: bold; }}"
                 f"QPushButton:hover {{ background: {tp['warn']}; }}")
        else:
            q = (f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {bd};"
                 f" border-radius: {rad}px; padding: 0 12px; font-size: 14px; }}"
                 f"QPushButton:hover {{ background: {hov}; border-color: {foc}; }}")
        return self._scale_qss(q, fs_pct) if fs_pct else q

    def _style_sched_btn(self, tp=None, fs_pct=None):
        tp = tp or self._theme_tokens_now()
        btn = getattr(self, "_sched_btn", None)
        if btn is None:
            return
        sched = getattr(self, "scheduler", None)
        running = bool(getattr(sched, "is_running", False))
        btn.setStyleSheet(self._left_btn_qss(tp, "sched_on" if running else "sched_off", fs_pct))

    def _style_left_controls(self, tp=None, fs_pct=None):
        """左栏控制条 + 扫描区统一换肤（紧凑、控件高度封顶）。"""
        tp = tp or self._theme_tokens_now()
        compact = self._left_btn_qss(tp, "compact", fs_pct)
        for attr in ("_src_detect_btn", "_task_cfg_btn", "_btn_mgr"):
            w = getattr(self, attr, None)
            if w:
                w.setStyleSheet(compact)
        prom = self._left_btn_qss(tp, "prominent", fs_pct)
        for attr in ("_btn_data", "_settings_btn"):
            w = getattr(self, attr, None)
            if w:
                w.setStyleSheet(prom)
        w = getattr(self, "_scan_btn", None)
        if w:
            w.setStyleSheet(self._left_btn_qss(tp, "primary", fs_pct))
        self._style_sched_btn(tp, fs_pct)
        bg = tp["surface_raised"]; fg = tp["text"]; bd = tp["border"]; rad = theme_tokens.RADIUS
        cb = getattr(self, "_strat_combo", None)
        if cb:
            cb.setStyleSheet(self._scale_qss(
                f"QComboBox {{ background: {bg}; color: {fg}; border: 1px solid {bd};"
                f" border-radius: {rad}px; padding: 0 8px; font-size: 14px; }}"
                f"QComboBox QAbstractItemView {{ background: {bg}; color: {fg}; }}", fs_pct))
        de = getattr(self, "_scan_date", None)
        if de:
            de.setStyleSheet(self._scale_qss(
                f"QDateEdit {{ background: {bg}; color: {fg}; border: 1px solid {bd};"
                f" border-radius: {rad}px; padding: 0 8px; font-size: 14px; }}", fs_pct))
        for lbl in getattr(self, "_src_labels", {}).values():
            lbl.setStyleSheet(self._scale_qss(f"color: {fg}; font-size: 14px;", fs_pct))
        # eltdx 指示器做成与「检测」按钮同尺寸同底色描边，视觉对齐
        sb = getattr(self, "_src_box", None)
        if sb:
            sb.setStyleSheet(self._scale_qss(
                f"QWidget#srcBox {{ background: {bg}; border: 1px solid {bd};"
                f" border-radius: {rad}px; }}", fs_pct))
        g = getattr(self, "_scan_grp", None)
        if g:
            g.set_border_color(bd)
            g.set_title_color(fg)
            g.set_background_color(tp["canvas"])
            g.set_title_font_size(fs(13))
            g.set_content_font_size(fs(12))
        # 顶部操作区整体描边：橙色调（warn）圆角框，和下面总览内容区分开
        box = getattr(self, "_left_top_box", None)
        if box:
            box.setStyleSheet(self._scale_qss(
                f"QFrame#leftTopBox {{ border: 1px solid {tp['warn']};"
                f" border-radius: 8px; background: transparent; }}", fs_pct))

    def _build_left_panel(self):
        w = QWidget()
        w.setMinimumWidth(scaled_size(300))
        lay = QVBoxLayout(w)
        lay.setSpacing(6)
        # 右侧多留 4px：中栏分割条有一定宽度，紧贴时左栏最右的数字会被压住看不清
        lay.setContentsMargins(8, 8, 12, 8)

        # ── 顶部状态行（流式布局，左栏拖窄时自动换行）──
        # eltdx + 检测 + 数据 + 设置 + 定时调度 + 任务配置 同排；宽度不够时后项换行。
        from ui.flow_layout import FlowContainer
        self._src_indicators = {}
        self._src_labels = {}
        bh = scaled_size(26)
        status = FlowContainer(margin=0, spacing=scaled_size(6))
        flow = status.flow()
        names = self.detector.registered_names()
        show = "eltdx" if "eltdx" in names else (names[0] if names else "")
        if show:
            src_box = QWidget()
            src_box.setObjectName("srcBox")
            src_box.setFixedHeight(bh)
            sb = QHBoxLayout(src_box)
            sb.setContentsMargins(12, 0, 12, 0)
            sb.setSpacing(6)
            dot = QLabel("●")
            dot.setToolTip(f"{show}: 未检测")
            dot.setStyleSheet("color: #8b949e; font-size: 14px; font-weight: bold;")
            lbl = QLabel(show)
            lbl.setStyleSheet("font-size: 14px;")
            self._src_indicators[show] = dot
            self._src_labels[show] = lbl
            self._src_box = src_box
            sb.addWidget(dot)
            sb.addWidget(lbl)
        self._src_detect_btn = QPushButton("检测")
        self._src_detect_btn.setFixedHeight(bh)
        self._src_detect_btn.clicked.connect(self._on_detect_check)
        self._btn_data = QPushButton("数据")
        self._btn_data.setFixedHeight(bh)
        self._btn_data.clicked.connect(self._on_open_data)
        flow.addWidget(self._btn_data)
        self._settings_btn = QPushButton("设置")
        self._settings_btn.setFixedHeight(bh)
        self._settings_btn.clicked.connect(self._on_open_settings)
        flow.addWidget(self._settings_btn)
        self._sched_btn = QPushButton("定时调度：已停止")
        self._sched_btn.setFixedHeight(bh)
        self._sched_btn.setCursor(Qt.PointingHandCursor)
        self._sched_btn.clicked.connect(self._on_sched_toggle)
        flow.addWidget(self._sched_btn)
        self._task_cfg_btn = QPushButton("⚙ 任务配置")
        self._task_cfg_btn.setFixedHeight(bh)
        self._task_cfg_btn.clicked.connect(self._on_task_config)
        flow.addWidget(self._task_cfg_btn)

        # 顶部控件（状态行 + 扫描区）整体套一个橙色圆角框：一眼看出是同一块操作区。
        # 用 QFrame 包住而不是给每个控件描边，避免一堆框线互相打架。
        top_box = QFrame()
        top_box.setObjectName("leftTopBox")
        tb = QVBoxLayout(top_box)
        tb.setContentsMargins(6, 6, 6, 6)
        tb.setSpacing(6)
        tb.addWidget(status)
        self._left_top_box = top_box
        lay.addWidget(top_box)

        # ── 扫描区（紧凑分组）：策略+策略管理 / 日期+扫描，两行等宽、按钮同尺寸 ──
        grp = FieldsetGroupBox("扫描")
        gl = grp.layout()
        gl.setSpacing(6)
        gl.setContentsMargins(10, 18, 10, 8)
        btn_w = scaled_size(88)
        r1 = QHBoxLayout()
        r1.setSpacing(6)
        self._strat_combo = QComboBox()
        self._strat_combo.addItems(list(self._strategies.keys()))
        self._strat_combo.setFixedHeight(bh)
        saved_strat = self._settings.value("strategy_name", "")
        if saved_strat in self._strategies:
            self._strat_combo.setCurrentText(saved_strat)
        self._strat_combo.currentTextChanged.connect(self._on_strategy_changed)
        r1.addWidget(self._strat_combo, 1)
        self._btn_mgr = QPushButton("策略管理")
        self._btn_mgr.setFixedSize(btn_w, bh)
        self._btn_mgr.clicked.connect(self._on_strategy_manager)
        r1.addWidget(self._btn_mgr)
        gl.addLayout(r1)
        r2 = QHBoxLayout()
        r2.setSpacing(6)
        self._scan_date = QDateEdit()
        self._scan_date.setCalendarPopup(True)
        self._scan_date.setDate(QDate.currentDate())
        self._scan_date.setDisplayFormat("yyyy-MM-dd")
        self._scan_date.setFixedHeight(bh)
        r2.addWidget(self._scan_date, 1)
        self._scan_btn = QPushButton("▶ 扫描")
        self._scan_btn.setFixedSize(btn_w, bh)
        self._scan_btn.clicked.connect(self._on_scan_clicked)
        r2.addWidget(self._scan_btn)
        gl.addLayout(r2)
        self._scan_pg = QProgressBar()
        self._scan_pg.setVisible(False)
        gl.addWidget(self._scan_pg)
        tb.addWidget(grp)
        self._scan_grp = grp

        # 左上「状态」框（金色边框，和上面的操作区一致）：Eltdx + 检测 + 体检入口。
        # 目的：取消左下角状态条、不再跨到中间栏；状态只在左上这一块。
        self._left_status_box = QFrame()
        self._left_status_box.setObjectName("leftStatusBox")
        _lsb = QHBoxLayout(self._left_status_box)
        _lsb.setContentsMargins(6, 4, 6, 4)
        _lsb.setSpacing(scaled_size(6))
        # 一行摘要；数据源状态/检测入口并入点击后的完整状态清单，避免重复显示
        self._left_health_btn = QPushButton("● 状态未检  ›")
        self._left_health_btn.setFlat(True)
        self._left_health_btn.setCursor(Qt.PointingHandCursor)
        self._left_health_btn.setToolTip("点开最近一次体检报告")
        self._left_health_btn.setStyleSheet(
            "text-align:left; padding:6px 10px; border:none; font-size:13px; font-weight:bold;")
        self._left_health_btn.clicked.connect(self._show_health_report)
        _lsb.addWidget(self._left_health_btn, 1)
        try:
            self._left_status_box.setStyleSheet(
                "QFrame#leftStatusBox { border: 1px solid %s; border-radius: 8px; background: transparent; }"
                % self._tokens_now()["warn"])
        except Exception:
            pass
        lay.insertWidget(0, self._left_status_box)   # 状态框单独放最上面（不和数据/设置共用外框）

        # ── 内容区：只保留总览（贪恐/涨跌停原位可展开图表），页签已移除 ──
        self._content_stack = QStackedWidget()
        from ui.overview_card import OverviewCard
        self._overview_card = OverviewCard(
            is_dark=get_setting(self._settings, "theme") == "深色",
            data_dir=self._tdx_path,
            provider=getattr(self, "provider", None),
            v1_loader=getattr(self.fg_engine, "load_history", None),
            log_cb=self._log,
            settings=self._settings)
        self._content_stack.addWidget(self._overview_card)
        self._overview_card.conceptRefreshRequested.connect(
            self._on_overview_concept_refresh_clicked)     # Top5 概念右边的「↻ 刷新」
        self._overview_card.conceptClicked.connect(
            self._on_overview_concept_clicked)              # Top5 概念行 → 展开成分股
        self._overview_card.conceptStockClicked.connect(
            self._on_concept_stock_clicked)                  # 成分股 → 右侧看 K 线
        self._overview_card.conceptStockMenuRequested.connect(
            self._on_concept_stock_menu)                     # 成分股右键 → 加入自选
        # 盘中快照/换肤经总览转发给内置图表引擎；总览常驻可见
        self._emotion_panel = self._overview_card
        self._current_nav_key = "overview"
        lay.addWidget(self._content_stack, 1)
        self._content_stack.setCurrentWidget(self._overview_card)
        self._style_left_controls()
        try:
            self._refresh_overview_card()
        except Exception as e:
            self._log(f"[总览] 初次刷新失败: {e}")
        return w

    def _build_center_panel(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        # ── 板块筛选（标签页风格）+ 复制键 ──
        self._mk_btns = {}
        mk_row = QHBoxLayout()
        mk_row.setSpacing(0)
        btn_style = self._center_mk_qss()
        for mk_id, mk_label in [("all", "全"), ("zhuban", "主"), ("chuangye", "创"), ("kechuang", "科")]:
            btn = QPushButton(mk_label + " (0)")
            btn.setCheckable(True)
            btn.setFixedHeight(32)
            btn.setStyleSheet(btn_style)
            btn.clicked.connect(lambda checked, b=btn, mid=mk_id: self._on_mk_filter(b, mid))
            self._mk_btns[mk_id] = btn
            mk_row.addWidget(btn)
        mk_row.addStretch()
        self._btn_search = QPushButton("搜索")
        self._btn_search.setStyleSheet(self._center_tool_qss())
        self._btn_search.clicked.connect(self._on_search)
        mk_row.addWidget(self._btn_search)
        self._btn_analysis = QPushButton("分析")
        self._btn_analysis.setCheckable(True)
        self._btn_analysis.setStyleSheet(self._center_tool_qss(True))
        self._btn_analysis.clicked.connect(self._on_analysis_toggled)
        mk_row.addWidget(self._btn_analysis)
        self._btn_daily_push = QPushButton("每日推送")
        self._btn_daily_push.setCheckable(True)
        self._btn_daily_push.setStyleSheet(self._center_tool_qss(True))
        self._btn_daily_push.clicked.connect(lambda checked: self._show_bottom_panel("daily_push") if checked else self._show_bottom_panel(None))
        mk_row.addWidget(self._btn_daily_push)
        self._wl_btn = QPushButton("自选")
        self._wl_btn.setCheckable(True)
        self._wl_btn.setStyleSheet(self._center_tool_qss(True))
        self._wl_btn.clicked.connect(lambda checked: self._show_bottom_panel("watchlist") if checked else self._show_bottom_panel(None))
        mk_row.addWidget(self._wl_btn)
        self._btn_turnover = QPushButton("成交排行")
        self._btn_turnover.setCheckable(True)
        self._btn_turnover.setStyleSheet(self._center_tool_qss(True))
        self._btn_turnover.clicked.connect(lambda checked: self._on_turnover_ranking(checked))
        mk_row.addWidget(self._btn_turnover)
        self._btn_copy = QPushButton("复制")
        self._btn_copy.setStyleSheet(self._center_tool_qss())
        self._btn_copy.clicked.connect(self._on_copy_results)
        mk_row.addWidget(self._btn_copy)
        lay.addLayout(mk_row)

        # ── 标签筛选行 ──
        self._tag_btns = {}
        tag_row = QHBoxLayout()
        tag_row.setSpacing(2)
        tag_style = self._center_tag_qss()
        tag_labels = [("all", "全部"), ("1日", "一日"), ("2日", "二日"),
                      ("3日", "三日"), ("4日", "四日"), ("5日", "五日"),
                      ("6日", "六日"), ("7日", "七日")]
        for tag_key, tag_label in tag_labels:
            btn = QPushButton(tag_label)
            btn.setCheckable(True)
            btn.setFixedHeight(26)
            btn.setStyleSheet(tag_style)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.clicked.connect(lambda checked, b=btn, t=tag_key: self._on_tag_filter(b, t))
            self._tag_btns[tag_key] = btn
            tag_row.addWidget(btn)
        self._tag_row_widget = QWidget()
        self._tag_row_widget.setLayout(tag_row)
        lay.addWidget(self._tag_row_widget)

        # ── 表格 ──
        self._scan_table = _NavTable(0, 9)
        self._scan_table.setHorizontalHeaderLabels(
            ["编号", "代码", "名称", "板块", "标签", "市场", "涨幅%", "三日收益", "评分"])
        hdr = self._scan_table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setMinimumSectionSize(self._MIN_TABLE_COLUMN_WIDTH)
        scan_defaults = {0: 40, 1: 70, 2: 120, 3: 120, 4: 50, 5: 50, 6: 70, 7: 80, 8: 60}
        for _c, _w in scan_defaults.items():
            self._scan_table.setColumnWidth(_c, _w)
        hdr.sectionResized.connect(self._on_scan_column_resized)
        self._scan_table.setSelectionBehavior(QTableWidget.SelectRows)
        self._scan_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._scan_table.setAlternatingRowColors(True)
        self._scan_table.setSortingEnabled(True)
        self._scan_table.cellClicked.connect(self._on_stock_clicked)
        self._scan_table.navActivated.connect(self._on_nav_activated)
        self._scan_table.navPreview.connect(self._on_nav_preview)
        self._scan_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._scan_table.customContextMenuRequested.connect(self._on_table_context_menu)
        # 默认居中对齐
        self._scan_table.verticalHeader().setVisible(False)
        self._scan_table.setStyleSheet(
            "QTableWidget::item { text-align: center; }")
        lay.addWidget(self._scan_table, 1)

        # 顶部分析视图（原输出选股结果区域；点「分析」切换）
        self._analysis_view = self._build_analysis_view()
        self._analysis_view.setVisible(False)
        lay.addWidget(self._analysis_view, 1)

        # ── 成交排行视图（点「成交排行」切换到中栏；非交易时段显示最近交易日快照）──
        # busy_check：成交排行自动刷新给重任务让路（慢机上否则会与下载/扫描抢磁盘）
        self._turnover_view = TurnoverView(self, tdx_path=self._tdx_path,
                                           busy_check=self._heavy_task_running)
        self._turnover_view.sig_open_stock.connect(self._on_search_select)
        self._turnover_view.sig_toggle_watchlist.connect(self._toggle_watch_stock)
        self._turnover_view.setVisible(False)
        lay.addWidget(self._turnover_view, 1)

        self._all_signals = []
        self._watchlist = {}
        self._load_watchlist()
        return w

    def _build_right_panel(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        self._kline = KLineWidget()
        self._kline.sig_double_clicked.connect(self._on_kline_double_clicked)
        self._kline.sig_need_more.connect(self._on_kline_need_more)
        self._kline_more_worker = None
        lay.addWidget(self._kline)
        return w

    def _build_fg_bar(self) -> QWidget:
        """贪恐指数进度条 — 仿 V3.2 风格: 恐 [========] 贪 数值 广/动/极 [趋势]"""
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(2, 0, 2, 0)
        lay.setSpacing(4)

        # 恐（配色/字号统一在 _apply_theme 里按 token + fs() 下发）
        self._fg_lbl_fear = QLabel("恐")
        lay.addWidget(self._fg_lbl_fear)

        # 进度条
        self._fg_bar_prog = QProgressBar()
        self._fg_bar_prog.setMinimum(0)
        self._fg_bar_prog.setMaximum(100)
        self._fg_bar_prog.setValue(50)
        self._fg_bar_prog.setTextVisible(False)
        self._fg_bar_prog.setFixedHeight(14)
        self._fg_bar_prog.setStyleSheet(self._fg_prog_qss())
        lay.addWidget(self._fg_bar_prog, 1)

        # 贪
        self._fg_lbl_greed = QLabel("贪")
        lay.addWidget(self._fg_lbl_greed)

        # 数值
        self._fg_bar_val = QLabel("50.0")
        self._fg_bar_val.setStyleSheet(self._fg_label_qss(self._theme_tokens_now()['text']))
        self._fg_bar_val.setAlignment(Qt.AlignCenter)
        self._fg_bar_val.setMinimumWidth(50)
        lay.addWidget(self._fg_bar_val)

        # 日期
        self._fg_bar_date = QLabel("")
        self._fg_bar_date.setStyleSheet(self._fg_label_qss(self._theme_tokens_now()['text_muted']))
        lay.addWidget(self._fg_bar_date)

        # 子指标: 广 / 动 / 极
        self._fg_bar_breadth = QLabel("")
        self._fg_bar_breadth.setStyleSheet(self._fg_label_qss(self._theme_tokens_now()['info']))
        lay.addWidget(self._fg_bar_breadth)

        self._fg_bar_momentum = QLabel("")
        self._fg_bar_momentum.setStyleSheet(self._fg_label_qss(self._theme_tokens_now()['warn']))
        lay.addWidget(self._fg_bar_momentum)

        self._fg_bar_extreme = QLabel("")
        self._fg_bar_extreme.setStyleSheet(self._fg_label_qss(self._theme_tokens_now()['danger']))
        lay.addWidget(self._fg_bar_extreme)

        # 计算按钮
        self._fg_calc_btn = QPushButton("计算")
        self._fg_calc_btn.setFixedHeight(26)
        self._fg_calc_btn.setCursor(Qt.PointingHandCursor)
        self._fg_calc_btn.setStyleSheet(self._fg_btn_qss(False))
        self._fg_calc_btn.clicked.connect(self._on_fg_calc)

        # 【特殊备注：可回滚·贪恐V2】贪恐 V2 面板入口。按钮文字刻意只用一个「V2」：
        # 这一行已经很挤，长文案在 130% 字体缩放下会把日期/指标挤掉。
        self._fg_v2_btn = QPushButton("V2")
        self._fg_v2_btn.setFixedHeight(26)
        self._fg_v2_btn.setMinimumWidth(52)
        self._fg_v2_btn.setCursor(Qt.PointingHandCursor)
        self._fg_v2_btn.setStyleSheet(self._fg_btn_qss(False))
        self._fg_v2_btn.setToolTipDuration(2500)
        self._fg_v2_btn.setToolTip(
            "贪恐指数 V2 面板（多因子 + 滚动分位）\n"
            "在右侧上方打开，点「← K线」或任意股票即可返回\n"
            "面板里还有「概念」页：同花顺概念/细分行业等权涨跌幅追踪"
        )
        self._fg_v2_btn.clicked.connect(self._show_emotion_v2)

        # 趋势按钮（靠右）
        self._fg_trend_btn = QPushButton("趋势")
        self._fg_trend_btn.setFixedHeight(26)
        self._fg_trend_btn.setMinimumWidth(64)
        self._fg_trend_btn.setCursor(Qt.PointingHandCursor)
        self._fg_trend_btn.setStyleSheet(self._fg_btn_qss(True))
        self._fg_trend_btn.setToolTipDuration(2500)
        self._fg_trend_btn.setToolTip(
            # 【特殊备注：可回滚·贪恐V2】中栏已改显示 V2，档位文案必须跟着换
            # （V2 是 7 档，不是 V1 的 5 档；V1 文案见 git 历史）
            "贪恐指数 V2 说明（多因子 + 滚动分位，8 因子含涨跌停/波动/风险偏好）\n"
            "「广」广度分位 · 「动」全市场动量分位 · 「量」成交额活跃度分位\n"
            "0-15 极度恐慌：情绪极弱，注意超跌机会\n"
            "15-30 恐慌：偏谨慎，等待止跌信号\n"
            "30-42 偏恐慌：情绪偏弱\n"
            "42-58 中性：趋势不明朗\n"
            "58-70 偏贪婪：情绪偏热，注意节奏\n"
            "70-85 贪婪：情绪偏热，注意节奏\n"
            "85-100 极度贪婪：注意追高风险\n"
            "盘中显示当日实时值（成交额按当前时刻折算全天），收盘后以日线口径为准\n"
            "仅供参考，不构成投资建议"
        )
        self._fg_trend_btn.clicked.connect(lambda: self._on_fg("trend"))
        lay.addStretch()
        lay.addWidget(self._fg_v2_btn)
        lay.addWidget(self._fg_trend_btn)

        w.setFixedHeight(32)
        return w

    def _on_open_data(self):
        from ui.data_dialog import DataDialog
        dlg = DataDialog(self)
        dlg.exec_()

    def _check_update_result_once(self):
        """启动时读上次更新结果：成功只记日志，失败提示一次（含日志路径）。"""
        try:
            from engine import updater
            updater.ensure_updates_readme(str(ROOT_DIR))
            result = updater.read_apply_result(str(ROOT_DIR))
            if not result:
                return
            if result.get("ok"):
                self._log("[更新] 上次更新完成: %s" % result.get("version", ""))
            else:
                message = str(result.get("message") or "未知原因")
                log_path = str(result.get("log") or "")
                self._log("[更新] 上次更新未完成: %s（日志 %s）" % (message, log_path))
                QMessageBox.warning(
                    self, "更新未完成",
                    "上次一键更新没有成功，程序已还原为原版本。\n\n"
                    "原因: %s\n日志: %s\n\n"
                    "可稍后在「设置 → 更新」重试，或手动运行「一键安装.bat」。"
                    % (message, log_path))
            updater.clear_apply_result(str(ROOT_DIR))
        except Exception as exc:
            self._log("[更新] 读取上次更新结果失败: %s" % exc)

    def _tray_one_click_update(self):
        """托盘入口：打开设置并切到「更新」页。"""
        self._on_open_settings(initial_tab="启动与更新")

    def _log_update(self, text):
        self._log(text)
        dlg = getattr(self, "_update_dialog", None)
        if dlg is not None:
            dlg.append_update_log(text)

    def _on_update_progress(self, done, total):
        dlg = getattr(self, "_update_dialog", None)
        if dlg is not None:
            dlg.set_update_progress(done, total)

    def _start_one_click_update(self, local=False):
        """一键更新：下载校验后由独立进程替换文件并重启（不静默安装）。"""
        worker = getattr(self, "_update_worker", None)
        if worker is not None and worker.isRunning():
            self._log("[更新] 已有更新任务在进行，请稍候")
            return
        busy = [t for t in self._task_registry.active()
                if t.get("kind") in self._TASK_GATED_KINDS]
        if busy:
            self._log("[更新] 已有重任务在运行（%s），请稍后再试"
                      % busy[0].get("name", "后台任务"))
            return
        dlg = getattr(self, "_update_dialog", None)
        if dlg is not None:
            dlg.set_update_running(True)
        token = str(self._settings.value("update/token", "") or "").strip()
        worker = _OneClickUpdateWorker(self, token=token, local=bool(local))
        worker.sig_log.connect(self._log_update)
        worker.sig_progress.connect(self._on_update_progress)
        worker.sig_staged.connect(self._on_update_staged)
        worker.sig_error.connect(lambda msg: self._log_update("[更新] 失败: %s" % msg))
        worker.finished.connect(self._on_update_worker_finished)
        self._update_worker = worker
        self._log("[更新] 已启动%s更新" % ("本地包" if local else "在线"))
        worker.start()

    def _on_update_worker_finished(self):
        self._update_worker = None
        dlg = getattr(self, "_update_dialog", None)
        if dlg is not None:
            dlg.set_update_running(False)

    def _on_update_staged(self, version, staging_dir):
        """更新包就绪：确认后启动独立进程替换文件并退出程序。"""
        from engine import updater
        dlg = getattr(self, "_update_dialog", None)
        if dlg is not None:
            dlg.set_update_latest(version)
            dlg.set_update_running(False)
        answer = QMessageBox.question(
            self, "立即更新",
            "已下载并校验 %s。\n\n现在会关闭本程序、替换程序文件并自动重启；"
            "market_data、logs、设置与 venv 都会保留。是否继续？" % version,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer != QMessageBox.Yes:
            self._log("[更新] 已取消，更新包保留在 temp/update")
            return
        try:
            updater.spawn_helper(str(ROOT_DIR), staging_dir, version, os.getpid())
            self._log("[更新] 正在退出并应用 %s ..." % version)
        except Exception as exc:
            self._log("[更新] 启动更新助手失败: %s" % exc)
            QMessageBox.warning(self, "更新失败", "无法启动更新助手: %s" % exc)
            return
        self._quit_app()

    def _on_open_settings(self, initial_tab=""):
        dlg = SettingsDialog(self, initial_tab=initial_tab)
        dlg.exec_()

    def _on_strategy_manager(self):
        """打开策略管理弹窗，关闭后刷新下拉框。"""
        from ui.strategy_manager_dialog import StrategyManagerDialog
        dlg = StrategyManagerDialog(self)
        dlg.exec_()
        self._load_strategies()
        self._strat_combo.blockSignals(True)
        self._strat_combo.clear()
        self._strat_combo.addItems(list(self._strategies.keys()))
        saved = self._settings.value("strategy_name", "")
        if saved in self._strategies:
            self._strat_combo.setCurrentText(saved)
        self._strat_combo.blockSignals(False)

    def _on_strategy_changed(self, name):
        if name in self._strategies:
            self._current_strategy = self._strategies[name]
            self._settings.setValue("strategy_name", name)
            self.scheduler.strategy = self._current_strategy
            self._log("策略: " + name)

    def _build_prefixes(self) -> list:
        """根据 QSettings 板块筛选构建代码前缀列表。"""
        prefixes = []
        if get_setting(self._settings, "inc_sh"):
            prefixes.append("60")
        if get_setting(self._settings, "inc_sz"):
            prefixes.append("00")
        if get_setting(self._settings, "inc_cy"):
            prefixes.append("30")
        if get_setting(self._settings, "inc_kc"):
            prefixes.append("68")
        return prefixes or ["60", "00", "30", "68"]

    def _on_sched_status(self, task, info):
        """定时任务失败时托盘/状态栏提示，同一天同一错误只提示一次。"""
        if not isinstance(info, dict) or info.get("status") != "failed":
            return
        error = info.get("error") or "未知错误"
        key = (task, datetime.now().strftime("%Y%m%d"), error)
        notified = getattr(self, "_sched_fail_notified", set())
        if key in notified:
            return
        notified.add(key)
        self._sched_fail_notified = notified
        label = self._TASK_LABELS.get(task, task)
        self._tray_notify(f"{label}失败", error)
        self._status.showMessage(f"{label}失败: {error}")


    def _hint_push_realtime_once(self):
        """启动提示：数据源无实时行情且启用了盘中推送时提示（静态检测，不联网）。"""
        if get_setting(self._settings, "data_source") != "TDX":
            return
        sched = getattr(self, "scheduler", None)
        if sched is None or not sched.has_push_schedule():
            return
        msg = "数据源 TDX 不支持实时行情，盘中推送将无法执行；可在设置中切换到 Eltdx/Mootdx/PyTdx"
        self._log(f"[提示] {msg}")
        self._tray_notify("盘中推送不可用", msg)
        self._status.showMessage(msg)


    def _on_sched_signals(self, mode, signals):
        if mode == "post_market":
            self._post_market_signals = signals
            self._post_market_date = datetime.now().strftime("%Y%m%d")
            self._tray_notify("盘后预筛选完成", f"共选出 {len(signals)} 只候选")
        elif mode == "strategy_push":
            self._tray_notify("策略推送完成", f"已推送 {len(signals)} 只股票")
            if getattr(self, "_bottom_mode", None) == "daily_push":
                self._daily_push_panel.refresh_if_relevant()
        elif mode == "daily_push_archive":
            if getattr(self, "_bottom_mode", None) == "daily_push":
                self._daily_push_panel.refresh_if_relevant()

    def _on_data_sync_complete(self):
        """数据下载完成后，如果有待扫描日期则自动扫描；同时补充贪恐指数。"""
        self._tray_notify("数据下载完成", "定时数据同步已完成")
        # 维护完成：本地日线已含当日已收盘 K 线，覆盖表即刻失效
        try:
            self._rt_overlay.clear()
        except Exception:
            pass
        data_status = self.scheduler.task_status.get("data_sync", {}).get("status")
        if data_status != "failed":
            self._notify_post_download("scheduler")
        pending = getattr(self, "_pending_scan_date", None)
        if not pending:
            return
        self._pending_scan_date = None
        if data_status == "failed":
            self._log(f"[扫描] 数据下载失败，无法自动扫描 {pending}")
            self._status.showMessage("数据下载失败，请检查网络后重试")
            return
        self._log(f"[扫描] 数据下载完成，自动扫描 {pending}...")
        self._status.showMessage(f"数据下载完成，正在扫描 {pending[:4]}-{pending[4:6]}-{pending[6:8]}...")
        self._do_scan(pending, after_download=True)
    def _is_trading_time(self, now=None) -> bool:
        """交易时段判定(与调度器口径一致 09:25-15:05)。"""
        now = now or datetime.now()
        hm = now.hour * 100 + now.minute
        return 925 <= hm <= 1505

    def _on_scan_clicked(self):
        """扫描进行中点击 → 取消; 空闲点击 → 开始扫描。"""
        worker = getattr(self, "_worker", None)
        if worker is not None and worker.isRunning():
            ev = getattr(self, "_cancel_event", None)
            if ev is not None:
                ev.set()
                self._log("[扫描] 正在取消...")
                self._scan_btn.setEnabled(False)
                self._scan_btn.setText("取消中...")
            return
        intraday_worker = getattr(self, "_intraday_worker", None)
        if intraday_worker is not None and intraday_worker.isRunning():
            ev = getattr(self, "_intraday_cancel", None)
            if ev is not None:
                ev.set()
                self._log("[盘中] 正在取消...")
                self._scan_btn.setEnabled(False)
                self._scan_btn.setText("取消中...")
            return
        self._on_scan()

    def _on_scan(self):
        if not self._current_strategy:
            # 全新安装（发布包不含策略）时这里是空列表：必须给出明确出口，
            # 否则点了「扫描」毫无反应，用户以为是程序坏了。
            self._log("[扫描] 还没有可用策略：请先在「策略管理」新建，"
                      "或把 strategies 文件夹拷到程序目录")
            self._status.showMessage("还没有可用策略")
            QMessageBox.information(
                self, "还没有策略",
                "当前没有任何策略，无法扫描。\n\n"
                "两种办法：\n"
                "1) 点左侧「策略管理 → + 新建策略」，输入策略名即可生成骨架；\n"
                "2) 把你已有的 strategies 文件夹整个拷到程序目录下，再来这里选。")
            return
        date = self._scan_date.date().toString("yyyyMMdd")
        data_ready = self._scan_data_ready(date)
        latest = self._get_cached_latest_date()
        mode = resolve_scan_mode(date, datetime.now(), latest or "", data_ready)
        if mode["mode"] == "intraday":
            # 最新交易日 + 盘中 → 盘中实时选股
            self._run_intraday_scan()
            return
        if mode["warn"]:
            # 最新交易日盘后且数据未齐 → 弹提示引导下载（数据已收盘则不弹）
            reply = QMessageBox.question(
                self, "数据缺失",
                mode["warn"] + "\n\n是否自动下载补全？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if reply == QMessageBox.Yes:
                self._start_download_then_scan(date)
            else:
                self._log(f"[扫描] 用户取消，数据未齐无法扫描 {date}")
                self._status.showMessage("就绪")
            return
        self._do_scan(date)

    def _scan_data_ready(self, date):
        """本地数据是否已覆盖目标日（收盘数据就绪）。"""
        ok = True
        try:
            if hasattr(self.provider, "has_date"):
                ok, _, _ = self.provider.has_date(date)
        except Exception:
            pass
        latest = self._get_cached_latest_date()
        if latest and date > latest:
            ok = False
        return ok

    def _start_download_then_scan(self, date):
        """触发数据下载，完成后自动扫描 date（下载中则提示等待）。"""
        if getattr(self, "_download_worker", None) and self._download_worker.isRunning():
            self._log("[扫描] 已有数据下载在进行，请等待完成")
            return
        self._pending_scan_date = date
        self._download_worker = SchedWorker(self.scheduler.trigger_download)
        self._download_worker.sig_log.connect(self._log)
        if self._track_task("数据下载", kind="download", weight=3, thread=self._download_worker) is None:
            self._pending_scan_date = None
            self._log("[下载] 已有重任务在运行，本次下载取消，请稍后再试")
            return
        self._download_worker.start()
        self._status.showMessage(f"正在下载数据... 完成后自动扫描 {date[:4]}-{date[4:6]}-{date[6:8]}")
        self._log(f"[扫描] 等待数据下载完成后自动扫描 {date}...")

    def _do_scan(self, date, after_download=False):
        if not self._current_strategy:
            return
        # 1) 非交易日 → 提示, 不扫描
        try:
            from domain.calendar import is_trade_day
            target_dt = datetime.strptime(date, "%Y%m%d")
            if not is_trade_day(target_dt):
                self._log(f"[扫描] {date[:4]}-{date[4:6]}-{date[6:8]} 非交易日，无需扫描")
                self._status.showMessage("非交易日，无需扫描")
                return
        except Exception:
            pass
        # 2) 校验本地数据是否已覆盖目标日（历史某天等收盘场景）
        ok, checked, reached = True, 0, 0
        try:
            if hasattr(self.provider, "has_date"):
                ok, checked, reached = self.provider.has_date(date)
        except Exception:
            pass
        latest = self._get_cached_latest_date()
        if latest and date > latest:
            ok = False
        if not ok and after_download:
            # 下载后自动扫描: 不弹窗避免循环, 提示后继续(数据不完整时结果可能偏少)
            self._log(f"[扫描] 下载后校验: 仅 {reached}/{checked} 只覆盖 {date}，仍继续扫描")
        elif not ok:
            reply = QMessageBox.question(
                self, "数据缺失",
                f"{date[:4]}-{date[4:6]}-{date[6:8]} 本地数据不足（最新: {latest[:4]}-{latest[4:6]}-{latest[6:8]}），是否自动下载？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if reply == QMessageBox.Yes:
                self._start_download_then_scan(date)
                return
            else:
                self._log(f"[扫描] 用户取消，数据不足无法扫描 {date}")
                self._status.showMessage("就绪")
                return
        if checked and reached < checked:
            self._log(f"[扫描] 数据校验: {reached}/{checked} 只已覆盖 {date}")
        if is_download_active():
            self._log("[扫描] 检测到数据下载进行中，扫描可能读到不完整数据")
        self._start_worker(date, with_realtime=False)

    def _start_worker(self, date, with_realtime):
        if getattr(self, "_worker", None) and self._worker.isRunning():
            self._log("[扫描] 已有扫描在进行")
            return
        self._last_scan_realtime = with_realtime
        self._last_scan_date = date
        self._cancel_event = threading.Event()
        self._scan_btn.setEnabled(True)
        self._scan_btn.setText("取消")
        self._scan_pg.setVisible(True)
        self._scan_table.setRowCount(0)
        prefixes = self._build_prefixes()
        self._worker = ScanWorker(self.scanner, self._current_strategy, date, prefixes,
                                  with_realtime=with_realtime, cancel_event=self._cancel_event)
        if self._track_task("扫描", kind="scan", weight=2, thread=self._worker) is None:
            self._scan_btn.setEnabled(True)
            self._scan_btn.setText("开始扫描")
            self._scan_pg.setVisible(False)
            self._log("[扫描] 已有重任务在运行，请稍后再试")
            return
        self._worker.sig_log.connect(self._log)
        self._worker.sig_result.connect(self._on_scan_result)
        self._worker.sig_done.connect(self._on_scan_done)
        self._worker.sig_progress.connect(lambda c, t, cd: self._scan_pg.setValue(int(c/t*100)) if t else None)
        self._worker.start()

    def _on_scan_done(self):
        self._scan_btn.setEnabled(True)
        self._scan_btn.setText("开始扫描")
        self._scan_pg.setVisible(False)
    def _check_realtime_support(self) -> bool:
        """检测当前 Provider 是否支持实时行情。"""
        try:
            rt = self.provider.get_realtime_quotes(["000001"])
            return isinstance(rt, dict) and len(rt) > 0
        except Exception:
            return False

    def _load_intraday_candidates(self) -> list:
        """读取当前策略的 A 日观察名单（strategies/{策略名}/watchlist.json）。"""
        if not self._current_strategy:
            return []
        try:
            return self.scheduler.get_watchlist(self._current_strategy.name)
        except Exception:
            return []

    def _run_intraday_scan(self):
        """盘中实时选股（内部）：加载昨日预筛选 watchlist → 拼接实时行情 → 快速扫描。"""
        if not self._current_strategy:
            self._log("[盘中] 未选择策略")
            return

        # 检测实时行情支持
        if not self._check_realtime_support():
            QMessageBox.warning(
                self, "数据源不支持",
                "当前数据源不支持实时行情。\n"
                "请检查数据源设置。"
            )
            return

        # 加载当前策略的 A 日观察名单
        candidates = self._load_intraday_candidates()

        if candidates:
            self._log(f"[盘中] 加载A日观察名单: {len(candidates)} 只")
        else:
            # 预筛选为空，弹窗引导
            reply = QMessageBox.question(
                self, "无预筛选结果",
                "暂无A日观察名单。\n\n是否先执行盘后预筛选？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes
            )
            if reply == QMessageBox.Yes:
                self._log("[盘中] 开始执行盘后预筛选...")
                self._run_prescreen()
                QMessageBox.information(
                    self, "提示",
                    "盘后预筛选已启动，完成后请再次点击盘中实时选股。"
                )
            return

        # 启动盘中扫描
        self._scan_btn.setEnabled(False)
        self._scan_pg.setVisible(True)

        class IntradayWorker(SafeWorker):
            sig_result = pyqtSignal(list)
            sig_log = pyqtSignal(str)
            sig_done = pyqtSignal()
            sig_progress = pyqtSignal(int, int, str)

            def __init__(self, scanner, strategy, today, codes, cancel_event=None):
                super().__init__()
                self.scanner = scanner
                self.strategy = strategy
                self.today = today
                self.codes = codes
                self.cancel_event = cancel_event

            def _run(self):
                try:
                    signals = self.scanner.run(
                        target_date=self.today,
                        strategy=self.strategy,
                        with_realtime=True,
                        codes=self.codes,
                        cancel_event=self.cancel_event,
                        log_callback=lambda m: self.sig_log.emit(m),
                        progress_callback=lambda c, t, cd: self.sig_progress.emit(c, t, cd),
                    )
                    self.sig_result.emit(signals)
                except Exception as e:
                    self.sig_log.emit(f"[盘中] 异常: {e}")
                    self.sig_result.emit([])
                self.sig_done.emit()

        today = datetime.now().strftime("%Y%m%d")
        self._last_scan_date = today
        self._last_scan_realtime = True
        self._intraday_cancel = threading.Event()
        self._intraday_worker = IntradayWorker(
            self.scanner, self._current_strategy, today, candidates,
            cancel_event=self._intraday_cancel,
        )
        if self._track_task("盘中选股", kind="scan", weight=2, thread=self._intraday_worker) is None:
            self._scan_btn.setEnabled(True)
            self._scan_pg.setVisible(False)
            self._log("[盘中] 已有重任务在运行，请稍后再试")
            return
        self._intraday_worker.sig_log.connect(self._log)
        self._intraday_worker.sig_result.connect(self._on_scan_result)
        self._intraday_worker.sig_done.connect(
            lambda: (
                self._scan_btn.setEnabled(True),
                self._scan_pg.setVisible(False),
            )
        )
        self._intraday_worker.sig_progress.connect(
            lambda c, t, cd: self._scan_pg.setValue(int(c/t*100)) if t else None
        )
        self._intraday_worker.start()

    def _on_scan_result(self, signals):
        self._all_signals = signals
        self._apply_mk_filter("all")
        self._mk_btns["all"].setChecked(True)
        self._tag_btns["all"].setChecked(True)
        # 更新标签按钮数字
        from collections import Counter
        tag_counts = Counter(s.tag for s in self._all_signals if s.tag)
        tag_labels_map = {"all": "全部", "1日": "一日", "2日": "二日",
                          "3日": "三日", "4日": "四日", "5日": "五日",
                          "6日": "六日", "7日": "七日"}
        for tag_key, btn in self._tag_btns.items():
            label = tag_labels_map.get(tag_key, tag_key)
            if tag_key == "all":
                btn.setText(f"{label}({len(self._all_signals)})")
            else:
                n = tag_counts.get(tag_key, 0)
                btn.setText(f"{label}({n})")
        # 取消/时间戳: 盘中=实时快照, 其它=本地数据日
        if getattr(self, "_cancel_event", None) and self._cancel_event.is_set():
            self._log(f"[扫描] 已取消 (保留已得 {len(signals)} 只结果)")
        if getattr(self, "_last_scan_realtime", False):
            self._status.showMessage(f"盘中实时: {len(signals)} 只 · 行情快照 {datetime.now():%H:%M}")
        else:
            latest = self._get_cached_latest_date()
            if latest:
                self._status.showMessage(f"本地数据: {len(signals)} 只 · 数据日 {latest[:4]}-{latest[4:6]}-{latest[6:8]}")
            else:
                self._status.showMessage(f"本地数据: {len(signals)} 只")
        self._archive_scan_to_disk()

    def _apply_mk_filter(self, mk_id: str):
        """按板块筛选。"""
        if mk_id == "all":
            filtered = self._all_signals
        elif mk_id == "zhuban":
            filtered = [s for s in self._all_signals if "主板" in (s.market or "")]
        elif mk_id == "chuangye":
            filtered = [s for s in self._all_signals if "创业" in (s.market or "")]
        elif mk_id == "kechuang":
            filtered = [s for s in self._all_signals if "科创" in (s.market or "")]
        else:
            filtered = self._all_signals
        self._mk_filtered = filtered  # 保存板块筛选结果
        self._apply_tag_filter("all")  # 重置标签筛选

    def _apply_tag_filter(self, tag_key: str):
        """按标签筛选并填充表格。"""
        base = getattr(self, '_mk_filtered', self._all_signals)
        if tag_key == "all":
            filtered = base
        else:
            filtered = [s for s in base if (s.tag or "") == tag_key]

        # watchlist filter
        if hasattr(self, "_wl_btn") and self._wl_btn.isChecked():
            filtered = [s for s in filtered if s.code in self._watchlist]

        self._current_view_signals = filtered
        self._scan_table.setSortingEnabled(False)
        self._scan_table.setRowCount(len(filtered))
        fwd_missing = []
        fwd_items = {}
        boards = self._board_lookup()
        for i, s in enumerate(filtered):
            # 0: 编号
            _it = NumericItem(str(i + 1), i + 1); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 0, _it)
            # 1: 代码
            _it = QTableWidgetItem(s.code); _it.setData(Qt.UserRole, s); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 1, _it)
            # 2: 名称
            _it = QTableWidgetItem(s.name or s.code); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 2, _it)
            # 3: 板块（申万二级，缓存缺失显示 —）
            _it = QTableWidgetItem(boards.get(s.code or "") or "—"); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 3, _it)
            # 4: 标签
            _it = QTableWidgetItem(s.tag); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 4, _it)
            # 5: 市场（缩写）
            mkt = s.market or ""
            if "主板" in mkt:
                mkt_short = "主"
            elif "创业" in mkt:
                mkt_short = "创"
            elif "科创" in mkt:
                mkt_short = "科"
            else:
                mkt_short = mkt[:1]
            _it = QTableWidgetItem(mkt_short); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 5, _it)
            # 6: 涨幅%（着色）
            pct = s.pct_chg
            pct_item = NumericItem(f"{pct:+.2f}%", pct); pct_item.setTextAlignment(Qt.AlignCenter)
            if pct > 0:
                pct_item.setForeground(Qt.red)
            elif pct < 0:
                pct_item.setForeground(Qt.darkGreen)
            else:
                pct_item.setForeground(self._zero_pct_foreground())
            self._scan_table.setItem(i, 6, pct_item)
            # 7: 三日涨幅
            fwd_code = s.code or ""
            fwd_date = str(getattr(s, "date", "") or "")
            found, fwd = self._get_cached_fwd(fwd_code, fwd_date)
            fwd_item = self._make_fwd_item(fwd, numeric=True)
            if not found and fwd_date:
                fwd_missing.append((fwd_code, fwd_date))
                fwd_items[(fwd_code, fwd_date)] = fwd_item
            self._scan_table.setItem(i, 7, fwd_item)
            # 8: 评分
            _it = NumericItem(self._format_score(s.score), s.score); _it.setTextAlignment(Qt.AlignCenter); self._scan_table.setItem(i, 8, _it)

        self._scan_table.setSortingEnabled(True)
        self._scan_table.sortByColumn(0, Qt.AscendingOrder)
        self._request_fwd_async(fwd_missing, {"numeric": True, "items": fwd_items})

        # 更新按钮数字
        total = len(self._all_signals)
        zhu = sum(1 for s in self._all_signals if "主板" in (s.market or ""))
        chuang = sum(1 for s in self._all_signals if "创业" in (s.market or ""))
        ke = sum(1 for s in self._all_signals if "科创" in (s.market or ""))
        self._mk_btns["all"].setText(f"全 ({total})")
        self._mk_btns["zhuban"].setText(f"主 ({zhu})")
        self._mk_btns["chuangye"].setText(f"创 ({chuang})")
        self._mk_btns["kechuang"].setText(f"科 ({ke})")
        self._status.showMessage(f"选出 {total} 只")
        self._update_status()
        self._prefetch_realtime_overlay([s.code for s in filtered])

    def _on_search(self):
        """Open search dialog."""
        is_dark = get_setting(self._settings, "theme") == "深色"
        dlg = SearchDialog(self, self.provider, self._on_search_select, None, is_dark,
                           on_toggle_watchlist=self._toggle_watch_stock,
                           watchlist_contains=lambda c: c in self._watchlist)
        dlg.exec_()

    def _merge_today_realtime(self, code, df, adj, force=False, now=None):
        """盘中把实时行情合成当日 K 线追加/更新（qfq/none 口径）。"""
        from ui.kline_loader import merge_today_realtime
        return merge_today_realtime(self.provider, code, df, adj, force=force, now=now)

    # ── 当日 K 线覆盖表（盘中预取） ──────────────────────────────────
    def _rt_overlay_supported(self) -> bool:
        """数据源是否支持实时行情（本地源永远看不到当日）。"""
        try:
            sup = getattr(self.provider, "supports_realtime", None)
            return bool(sup()) if sup is not None else False
        except Exception:
            return False

    def _rt_overlay_window_open(self) -> bool:
        """当前是否在「可预取当日 K 线」的交易时段窗口内。"""
        try:
            from domain.calendar import is_trade_day
            now = datetime.now()
            if not is_trade_day(now):
                return False
            return RT_MERGE_WINDOW[0] <= now.strftime("%H:%M") <= RT_MERGE_WINDOW[1]
        except Exception:
            return False

    def _prefetch_realtime_overlay(self, codes):
        """名单就绪后批量预取当日 K 线；非交易时段/不支持实时则静默跳过。

        只做「提前备好」——不落盘、不改动分析口径，失败也不影响原有实时补充链路。
        """
        codes = [c for c in dict.fromkeys(codes or []) if c]
        if not codes:
            return
        self._rt_overlay_codes = codes[:RT_OVERLAY_LIMIT]
        worker = getattr(self, "_rt_overlay_worker", None)
        if worker is not None and worker.isRunning():
            return
        if not self._rt_overlay_supported() or not self._rt_overlay_window_open():
            return
        from ui.kline_loader import OverlayFetchWorker
        worker = OverlayFetchWorker(self.provider, self._rt_overlay,
                                    self._rt_overlay_codes, self)
        worker.sig_error.connect(self._on_worker_error)
        worker.finished.connect(self._on_rt_overlay_finished)
        self._rt_overlay_worker = worker
        worker.start()
        self._rt_overlay_timer_start()

    def _rt_overlay_timer_start(self):
        """每 60s 用同一份名单刷新覆盖表，保证点股时拿到的是新鲜快照。"""
        timer = getattr(self, "_rt_overlay_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.timeout.connect(self._rt_overlay_tick)
            self._rt_overlay_timer = timer
        if not timer.isActive():
            timer.start(60000)

    def _rt_overlay_tick(self):
        if not self._rt_overlay_supported() or not self._rt_overlay_window_open():
            timer = getattr(self, "_rt_overlay_timer", None)
            if timer is not None:
                timer.stop()
            return
        codes = getattr(self, "_rt_overlay_codes", None)
        if codes:
            self._prefetch_realtime_overlay(codes)

    def _on_rt_overlay_finished(self):
        worker = self.sender()
        if worker is self._rt_overlay_worker:
            worker.deleteLater()
            self._rt_overlay_worker = None

    def _show_kline(self, code, name, sig=None):
        """统一打开 K 线：后台加载，最新请求优先，避免 UI 线程读盘/联网卡顿。"""
        self._kline_seq += 1
        self._kline_no_more = False     # 新股票：允许再次往前加载
        self._kline_cap_logged = False
        adj = self._scanner_adj_mode()
        self._kline_pending = (self._kline_seq, code, name, sig, adj)
        self._kline.set_loading(code, name)
        self._start_next_kline_load()

    def _kline_max_bars(self):
        """K线一次加载根数：固定 800。

        目的：设置「显示根数=全部」不再一次读全量历史；只加载最近 800 根，
        用户往左翻到边界时再由 _on_kline_need_more 追加更早一批 800 根。
        """
        return 800

    def _start_next_kline_load(self):
        """串行加载最新待显示股票；旧请求完成后丢弃旧结果并加载最新项。"""
        if getattr(self, "_kline_worker", None) is not None:
            return
        pending = getattr(self, "_kline_pending", None)
        if not pending:
            return
        seq, code, name, sig, adj = pending
        from ui.kline_loader import KLineLoadWorker
        try:
            rt_row = self._rt_overlay.get(code)
        except Exception:
            rt_row = None
        worker = KLineLoadWorker(self.provider, seq, code, name, sig, adj, self,
                                 rt_row=rt_row, max_bars=self._kline_max_bars())
        worker.sig_loaded.connect(self._on_kline_loaded)
        worker.sig_load_error.connect(self._on_kline_load_error)
        self._kline_worker = worker
        worker.start()

    def _render_kline(self, code, name, sig, df):
        focus_date = ""
        tag = ""
        meta = None
        if sig is not None:
            focus_date = sig.date
            tag = sig.tag or ""
            meta = sig.meta
        else:
            # 自选池无日期语义：回退当前视图中的首个同 code 信号（旧行为）
            for s in getattr(self, "_current_view_signals", None) or getattr(self, "_all_signals", []):
                if s.code == code:
                    focus_date = s.date
                    tag = s.tag or ""
                    break
        signal_date = None
        if df is not None and focus_date:
            signal_date = self._calc_signal_date(df, focus_date, tag)
        self._kline.load_stock(
            code, name, df, focus_date, tag,
            meta=meta, signal_date=signal_date,
        )
        self._kline_start_intraday_refresh(code, name, sig)

    def _on_kline_loaded(self, seq, code, name, sig, df):
        worker = self.sender()
        adj = getattr(worker, "_adj", self._scanner_adj_mode())
        if worker is self._kline_worker:
            worker.deleteLater()
            self._kline_worker = None
        if seq == self._kline_seq:
            self._kline_pending = None
            self._render_kline(code, name, sig, df)
            # 覆盖表已把当日那根并进首帧 → 无需再拉一次实时，消灭二次重绘
            if df is not None and not getattr(worker, "rt_row_applied", False):
                self._request_kline_realtime(seq, code, name, sig, adj, df)
        self._start_next_kline_load()

    def _on_kline_need_more(self):
        """「显示根数=全部」滚到已加载数据最左：后台再取更早 800 根。

        目的：保持每次只读/只驻留少量日线；不阻塞 UI、不跨股票串数据。
        """
        try:
            w = getattr(self, "_kline", None)
            if w is None or getattr(self, "_kline_more_worker", None) is not None:
                return
            if getattr(self, "_kline_no_more", False):
                return       # 已到最早一根，拖动不再反复请求
            if w._view_bars_setting() != 0.0:
                return
            if int(getattr(w, "_n", 0) or 0) >= self._KLINE_LAZY_MAX_BARS:
                # 内存上限：停止继续加载并只提示一次；换股票会重置
                self._kline_no_more = True
                if not getattr(self, "_kline_cap_logged", False):
                    self._kline_cap_logged = True
                    try:
                        self._log(f"[K线] 已加载到内存上限 {self._KLINE_LAZY_MAX_BARS} 根，停止继续加载；换一只股票或改显示根数可重新开始")
                    except Exception:
                        pass
                return
            code = str(getattr(w, "_code", "") or "")
            name = str(getattr(w, "_name", "") or "")
            old_n = int(getattr(w, "_n", 0) or 0)
            if not code or old_n <= 0:
                return
            seq = int(getattr(self, "_kline_seq", 0))
            from ui.kline_loader import KLineLoadWorker
            worker = KLineLoadWorker(self.provider, seq, code, name, None,
                                     self._scanner_adj_mode(), self,
                                     max_bars=old_n + 800)
            worker.sig_loaded.connect(self._on_kline_more_loaded)
            worker.sig_load_error.connect(self._on_kline_more_error)
            self._kline_more_worker = worker
            worker.start()
        except Exception as e:
            try:
                self._log(f"[K线] 加载更早数据失败: {e}")
            except Exception:
                pass
            self._kline_more_worker = None

    def _on_kline_more_error(self, *_args):
        worker = self.sender()
        if worker is self._kline_more_worker:
            worker.deleteLater()
            self._kline_more_worker = None

    def _on_kline_more_loaded(self, seq, code, name, sig, df):
        """更早 800 根返回：替换数据但平移 X 轴，用户正在看的那段视图不跳。"""
        worker = self.sender()
        w = getattr(self, "_kline", None)
        if worker is not self._kline_more_worker:
            return
        if w is None or seq != self._kline_seq or code != getattr(w, "_code", ""):
            worker.deleteLater()
            self._kline_more_worker = None
            return
        old_n = int(getattr(w, "_n", 0) or 0)
        new_n = len(df) if df is not None else 0
        if new_n <= old_n:
            self._kline_no_more = True
        try:
            if new_n > old_n:
                old_x = list(w._plot_k.getViewBox().viewRange()[0])
                # worker 仍挂在 _kline_more_worker 上：load_stock 内触发 rangeChanged 时
                # 不会再次发 need_more，避免同一轮滚动连发多次请求。
                w.load_stock(code, name, df, getattr(w, "_focus_date", ""),
                             getattr(w, "_tag", ""), meta=getattr(w, "_last_meta", None),
                             signal_date=getattr(w, "_signal_date", None))
                added = new_n - old_n
                w._plot_k.getViewBox().setXRange(old_x[0] + added, old_x[1] + added, padding=0)
                w._rescale_vol_axis()
        except Exception as e:
            try:
                self._log(f"[K线] 应用更早数据失败: {e}")
            except Exception:
                pass
        finally:
            if worker is self._kline_more_worker:
                worker.deleteLater()
                self._kline_more_worker = None

    def _request_kline_realtime(self, seq, code, name, sig, adj, df):
        """本地日线已先渲染后，后台补当日实时行情并增量刷新。"""
        worker = getattr(self, "_kline_rt_worker", None)
        if worker is not None and worker.isRunning():
            self._kline_rt_pending = (seq, code, name, sig, adj, df)
            return
        self._kline_rt_pending = None
        from ui.kline_loader import KLineRealtimeWorker
        worker = KLineRealtimeWorker(self.provider, seq, code, name, sig, adj, df, self)
        worker.sig_loaded.connect(self._on_kline_realtime_loaded)
        worker.finished.connect(self._on_kline_realtime_finished)
        self._kline_rt_worker = worker
        worker.start()

    def _on_kline_realtime_loaded(self, seq, code, name, sig, df):
        if seq == self._kline_seq:
            current = getattr(self._kline, "_df", None)
            try:
                # 懒加载已把更早的批次并进当前数据(行数更多)时，不让旧实时结果把它覆盖回 800 根
                if current is not None and df is not None and len(current) > len(df):
                    return
                if current is not None and df is not None and df.equals(current):
                    return
            except Exception:
                pass
            self._kline.update_realtime(code, name, df)

    def _on_kline_realtime_finished(self):
        worker = self.sender()
        if worker is self._kline_rt_worker:
            worker.deleteLater()
            self._kline_rt_worker = None
        pending = self._kline_rt_pending
        self._kline_rt_pending = None
        if pending is not None:
            self._request_kline_realtime(*pending)

    def _on_kline_load_error(self, seq, code, error):
        worker = self.sender()
        if worker is self._kline_worker:
            worker.deleteLater()
            self._kline_worker = None
        if seq == self._kline_seq:
            pending = getattr(self, "_kline_pending", None)
            name = pending[2] if pending else ""
            self._kline_pending = None
            self._kline.load_stock(code, name, None, "", "")
            self._log(f"[K线] {code} 加载失败: {error}")
        self._start_next_kline_load()

    def _kline_start_intraday_refresh(self, code, name, sig):
        """盘中每分钟刷新当日 K 线；非交易日/非盘中时段不启动。"""
        try:
            timer = getattr(self, "_kline_refresh_timer", None)
            if timer is not None:
                timer.stop()
                timer.deleteLater()
            from domain.calendar import is_trade_day
            now = datetime.now()
            if not is_trade_day(now):
                return
            if not (RT_MERGE_WINDOW[0] <= now.strftime("%H:%M") <= RT_MERGE_WINDOW[1]):
                return
            timer = QTimer(self)
            timer.timeout.connect(lambda: self._refresh_kline_today(code, name, sig))
            timer.start(60000)
            self._kline_refresh_timer = timer
        except Exception:
            pass

    def _refresh_kline_today(self, code, name, sig):
        """盘中刷新：重拉本地日线 + 实时当日 K，保留 x 视图范围。"""
        try:
            from domain.calendar import is_trade_day
            now = datetime.now()
            if (not is_trade_day(now)
                    or not (RT_MERGE_WINDOW[0] <= now.strftime("%H:%M") <= RT_MERGE_WINDOW[1])):
                timer = getattr(self, "_kline_refresh_timer", None)
                if timer is not None:
                    timer.stop()
                return
            adj_mode = get_setting(self._settings, "adj_mode")
            adj_map = {"前复权": "qfq", "后复权": "hfq", "不复权": "none"}
            adj = adj_map.get(adj_mode, "qfq")
            vb = self._kline._plot_k.getViewBox()
            xr = vb.viewRange()[0] if vb is not None else None
            df = self.provider.get_kline(code, self._kline_max_bars(), adjust=adj)
            try:
                rt_row = self._rt_overlay.get(code)
            except Exception:
                rt_row = None
            if rt_row is not None:
                # 覆盖表命中：直接合并，不再联网
                try:
                    df = merge_realtime_row(df, rt_row)
                except Exception:
                    df = self._merge_today_realtime(code, df, adj, force=True)
            else:
                df = self._merge_today_realtime(code, df, adj, force=True)
            # 实时数据未变化时跳过重渲染（避免每分钟闪烁）
            try:
                kc = getattr(self._kline, "_np_c", None)
                kd = getattr(self._kline, "_dates", None)
                if (kc is not None and len(kc) and kd is not None and len(kd)
                        and df is not None and len(df)):
                    if (str(kd[-1])[-8:] == str(df["date"].iloc[-1])
                            and abs(float(kc[-1]) - float(df["close"].iloc[-1])) < 1e-9):
                        return
            except Exception:
                pass
            focus_date = tag = ""
            meta = None
            if sig is not None:
                focus_date = sig.date
                tag = sig.tag or ""
                meta = sig.meta
            signal_date = None
            if df is not None and focus_date:
                signal_date = self._calc_signal_date(df, focus_date, tag)
            self._kline.load_stock(
                code, name, df, focus_date, tag,
                meta=meta, signal_date=signal_date,
            )
            if xr is not None:
                try:
                    self._kline._plot_k.getViewBox().setXRange(xr[0], xr[1], padding=0)
                except Exception:
                    pass
        except Exception:
            pass

    def _on_search_select(self, code, name):
        """Handle stock selection from search dialog."""
        self._show_kline(code, name)

    def _build_wl_table(self, columns=5, table_key=None):
        """Build bottom shared panel table; analysis uses a 7-column variant."""
        w = _NavTable(0, columns)
        if columns == 7 and table_key == "analysis":
            w.setHorizontalHeaderLabels(["代码", "名称", "板块", "策略", "日期", "三日收益", "评分"])
            hdr = w.horizontalHeader()
            hdr.setSectionResizeMode(QHeaderView.Interactive)
            hdr.setMinimumSectionSize(self._MIN_TABLE_COLUMN_WIDTH)
            # 列宽与 _TABLE_DEFAULT_WIDTHS 同源：恢复持久化列宽时的兜底也是这份表
            for c, width in enumerate(self._TABLE_DEFAULT_WIDTHS["_analysis_table"]):
                w.setColumnWidth(c, width)
        else:
            w.setHorizontalHeaderLabels(["代码", "名称", "市场", "策略", "日期"])
            hdr = w.horizontalHeader()
            hdr.setSectionResizeMode(QHeaderView.Interactive)
            hdr.setMinimumSectionSize(self._MIN_TABLE_COLUMN_WIDTH)
            defaults = {0: 70, 1: 80, 2: 44, 3: 90, 4: 90}
            for c, width in defaults.items():
                w.setColumnWidth(c, width)
        w.setSelectionBehavior(QTableWidget.SelectRows)
        w.setEditTriggers(QTableWidget.NoEditTriggers)
        w.setAlternatingRowColors(True)
        w.verticalHeader().setVisible(False)
        w.cellClicked.connect(self._on_stock_clicked)
        w.navActivated.connect(self._on_nav_activated)
        w.navPreview.connect(self._on_nav_preview)
        # 表头点击排序（数值列用 NumericItem，按真实值排而不是按文本）
        w.setSortingEnabled(True)
        w.setContextMenuPolicy(Qt.CustomContextMenu)
        w.customContextMenuRequested.connect(self._on_table_context_menu)
        w.setStyleSheet("QTableWidget::item { text-align: center; }")
        if table_key != "analysis":
            w.horizontalHeader().sectionResized.connect(self._on_wl_column_resized)
        return w

    def _on_analysis_column_resized(self, *args):
        if self._programmatic_column_resize:
            return
        self._update_table_base_widths("_analysis_table")
        if getattr(self, "_analysis_width_timer", None) is None:
            self._analysis_width_timer = QTimer(self)
            self._analysis_width_timer.setSingleShot(True)
            self._analysis_width_timer.setInterval(400)
            self._analysis_width_timer.timeout.connect(self._save_analysis_column_widths)
        self._analysis_width_timer.start()

    def _save_analysis_column_widths(self):
        tbl = getattr(self, "_analysis_table", None)
        if tbl is None:
            return
        for c in range(tbl.columnCount()):
            header = tbl.horizontalHeaderItem(c)
            label = header.text() if header is not None else str(c)
            self._settings.setValue(f"analysis/columns/{label}", tbl.columnWidth(c))

    def _restore_analysis_column_widths(self):
        tbl = getattr(self, "_analysis_table", None)
        if tbl is None:
            return
        for c in range(tbl.columnCount()):
            header = tbl.horizontalHeaderItem(c)
            label = header.text() if header is not None else str(c)
            saved = self._settings.value(f"analysis/columns/{label}")
            if saved is not None:
                safe_w = self._sanitize_column_width(saved)
                if safe_w is not None:
                    tbl.setColumnWidth(c, safe_w)
                else:
                    tbl.setColumnWidth(c, self._TABLE_DEFAULT_WIDTHS["_analysis_table"][c])

    def _on_wl_column_resized(self, *args):
        if self._programmatic_column_resize:
            return
        self._update_table_base_widths("_wl_table")
        if getattr(self, "_wl_width_timer", None) is None:
            self._wl_width_timer = QTimer(self)
            self._wl_width_timer.setSingleShot(True)
            self._wl_width_timer.setInterval(400)
            self._wl_width_timer.timeout.connect(self._save_wl_column_widths)
        self._wl_width_timer.start()

    def _wl_column_mode(self):
        mode = getattr(self, "_bottom_mode", None)
        return mode if mode in ("watchlist", "prescreen") else "watchlist"

    def _save_wl_column_widths(self):
        tbl = getattr(self, "_wl_table", None)
        if tbl is None:
            return
        mode = self._wl_column_mode()
        for c in range(tbl.columnCount()):
            header = tbl.horizontalHeaderItem(c)
            label = header.text() if header is not None else str(c)
            self._settings.setValue(f"columns/{mode}/{label}", tbl.columnWidth(c))

    def _restore_wl_column_widths(self):
        tbl = getattr(self, "_wl_table", None)
        if tbl is None:
            return
        mode = self._wl_column_mode()
        for c in range(tbl.columnCount()):
            header = tbl.horizontalHeaderItem(c)
            label = header.text() if header is not None else str(c)
            saved = self._settings.value(f"columns/{mode}/{label}")
            if saved is not None:
                safe_w = self._sanitize_column_width(saved)
                if safe_w is not None:
                    tbl.setColumnWidth(c, safe_w)
                else:
                    tbl.setColumnWidth(c, self._TABLE_DEFAULT_WIDTHS["_wl_table"][c])

    def _on_scan_column_resized(self, *args):
        if self._programmatic_column_resize:
            return
        self._update_table_base_widths("_scan_table")
        if getattr(self, "_scan_width_timer", None) is None:
            self._scan_width_timer = QTimer(self)
            self._scan_width_timer.setSingleShot(True)
            self._scan_width_timer.setInterval(400)
            self._scan_width_timer.timeout.connect(self._save_scan_column_widths)
        self._scan_width_timer.start()

    def _save_scan_column_widths(self):
        tbl = getattr(self, "_scan_table", None)
        if tbl is None:
            return
        widths = [tbl.columnWidth(c) for c in range(tbl.columnCount())]
        self._settings.setValue(self._SCAN_COL_WIDTHS_KEY, widths)

    def _zero_pct_foreground(self):
        """0% 在浅色主题用黑色，深色主题用浅灰，保证可见。"""
        dark = str(get_setting(self._settings, "theme")) == "深色"
        return QColor("#c9d1d9") if dark else QColor(Qt.black)

    def _current_name_map(self):
        """当前名称表（只读本地缓存，绝不触网）；不可用/异常时返回 {}。"""
        try:
            getter = getattr(self.provider, "get_stock_name_map", None)
            return getter() if callable(getter) else {}
        except Exception:
            return {}

    def _board_lookup(self):
        """代码 -> 板块名（申万二级）快照：只读随包缓存，绝不触网。

        缓存文件在成交排行后台刷新后会换 mtime，这里按 mtime 重载一次，避免
        主界面一直用旧的行业缓存；异机部署（没装 QMT）读缓存即可，读不到返回 {}。
        """
        from config import DATA_DIR
        path = DATA_DIR / "turnover_industry.json"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        if (getattr(self, "_board_map_cache", None) is None
                or mtime != getattr(self, "_board_map_mtime", None)):
            try:
                from engine.turnover_source import IndustryStore
                mapping = IndustryStore().mapping()
            except Exception:
                mapping = {}
            self._board_map_cache = mapping
            self._board_map_mtime = mtime
        return self._board_map_cache

    @staticmethod
    def _short_date(value) -> str:
        """归档日期列只写 6 位：'20260805' -> '260805'。"""
        s = str(value or "")
        return s[2:] if len(s) == 8 and s.startswith("20") else s

    @staticmethod
    def _short_strategy(value) -> str:
        """策略列只写名称前两个字（完整名在分析面板下拉与状态栏里）。"""
        return str(value or "")[:2]

    @staticmethod
    def _resolve_display_name(code, name, name_map=None):
        """显示用股票名称：归档快照失效时用当前名称表兜底。

        为什么需要：归档（分析/盘中/推送）里的 name 是「写入当时的快照」，扫描时名称表
        缺条目就会把代码当名字写进去（engine/scanner.py:520/:703），空名称表的新机器上
        整份归档的 name 全是代码；而分析面板只读这份快照，渲染时不会再查表，于是界面上
        表现为「所有股票都没有名字」。这里在显示层兜底，从而不必重写历史归档、也不必
        为了看一眼名称而全量重扫。

        为什么清洗：通达信老数据把 3 字名按 4 字位宽用空格补齐（"三 力 士"、"万 科Ａ"），
        居中显示时会像多缩进了一格，因此归档名与表内名都过一遍 clean_stock_name
        （去空白 + 全角折半角），三种字数的名称才会对齐一致。

        边界：纯显示逻辑——不落盘、不联网、不改归档；名称确实查不到时回落代码，
        任何异常都安静回落，绝不影响选股、出图与推送。
        """
        code = str(code or "")

        def _clean(value):
            try:
                return clean_stock_name(value)
            except Exception:
                return str(value or "").strip()

        snap = _clean(name)
        if snap and snap != code:
            return snap
        try:
            got = (name_map or {}).get(code)
        except Exception:
            got = None
        got = _clean(got)
        return got or code

    def _centered_item(self, text):
        item = QTableWidgetItem(str(text))
        item.setTextAlignment(Qt.AlignCenter)
        return item

    # ── 表头点击排序：实现见 ui/nav_table.py（各表格共用） ──
    def _finish_table_fill(self, table, numeric_cols=None) -> None:
        finish_table_fill(table, numeric_cols)

    @staticmethod
    def _format_score(score):
        """评分仅展示四舍五入后的整数，无评分保留占位符。"""
        if isinstance(score, (int, float)):
            return str(int(score + 0.5))
        return "—"

    def _analysis_pct_item(self, value):
        text = f"{value:+.2f}%" if value is not None else "--"
        item = QTableWidgetItem(text)
        item.setTextAlignment(Qt.AlignCenter)
        if value is not None:
            if value > 0:
                item.setForeground(Qt.red)
            elif value < 0:
                item.setForeground(Qt.darkGreen)
            else:
                item.setForeground(self._zero_pct_foreground())
        return item

    def _build_analysis_view(self):
        """顶部分析视图：控制条(策略/上下一日/状态/日历开关/扫描该日 + 年月/扫描本月) + 日历(可折叠) + 分析表格。"""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        # ── 两行网格：上行按日 / 下行按月；最右「年度扫描」跨两行 ─────────
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        self._analysis_strat_combo = QComboBox()
        self._analysis_strat_combo.setMinimumWidth(150)
        self._analysis_strat_combo.setFixedHeight(28)
        self._analysis_strat_combo.currentTextChanged.connect(self._on_analysis_strategy_changed)
        grid.addWidget(self._analysis_strat_combo, 0, 0)

        self._analysis_prev_btn = QPushButton("上一日")
        self._analysis_prev_btn.setFixedHeight(28)
        self._analysis_prev_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_prev_btn.clicked.connect(self._on_prev_analysis_date)
        grid.addWidget(self._analysis_prev_btn, 0, 1)

        self._analysis_date_btn = QPushButton("--.--.--")
        self._analysis_date_btn.setFixedHeight(28)
        self._analysis_date_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_date_btn.setToolTip("点击打开日历选择日期")
        self._analysis_date_btn.clicked.connect(self._on_analysis_toggle_calendar)
        grid.addWidget(self._analysis_date_btn, 0, 2)

        self._analysis_next_btn = QPushButton("下一日")
        self._analysis_next_btn.setFixedHeight(28)
        self._analysis_next_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_next_btn.clicked.connect(self._on_next_analysis_date)
        grid.addWidget(self._analysis_next_btn, 0, 3)

        self._analysis_scan_btn = QPushButton("扫描该日")
        self._analysis_scan_btn.setFixedHeight(28)
        self._analysis_scan_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_scan_btn.clicked.connect(self._on_analysis_scan_day)
        grid.addWidget(self._analysis_scan_btn, 0, 4)

        # 下行：[2026年][6月] / 上一月 / 本月汇总 / 下一月 / 重扫本月
        self._analysis_month_picker = QWidget()
        pick = QHBoxLayout(self._analysis_month_picker)
        pick.setContentsMargins(0, 0, 0, 0)
        pick.setSpacing(0)
        self._analysis_year_spin = _AnalysisYearCombo()
        self._analysis_year_spin.setFixedHeight(28)
        pick.addWidget(self._analysis_year_spin, 1)
        self._analysis_month_combo = QComboBox()
        self._analysis_month_combo.addItems([f"{m}月" for m in range(1, 13)])
        self._analysis_month_combo.setCurrentIndex(datetime.now().month - 1)
        self._analysis_month_combo.setFixedHeight(28)
        pick.addWidget(self._analysis_month_combo, 1)
        grid.addWidget(self._analysis_month_picker, 1, 0)

        self._analysis_prev_month_btn = QPushButton("上一月")
        self._analysis_prev_month_btn.setFixedHeight(28)
        self._analysis_prev_month_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_prev_month_btn.clicked.connect(self._on_analysis_prev_month)
        grid.addWidget(self._analysis_prev_month_btn, 1, 1)

        self._analysis_month_sum_btn = QPushButton("本月汇总")
        self._analysis_month_sum_btn.setFixedHeight(28)
        self._analysis_month_sum_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_month_sum_btn.clicked.connect(self._on_analysis_month_summary)
        self._analysis_month_sum_btn.setToolTip(
            "按月汇总当月归档；缺的交易日会自动补扫（补缺）后再汇总。")
        grid.addWidget(self._analysis_month_sum_btn, 1, 2)

        self._analysis_next_month_btn = QPushButton("下一月")
        self._analysis_next_month_btn.setFixedHeight(28)
        self._analysis_next_month_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_next_month_btn.clicked.connect(self._on_analysis_next_month)
        grid.addWidget(self._analysis_next_month_btn, 1, 3)

        self._analysis_month_force_btn = QPushButton("重扫本月")
        self._analysis_month_force_btn.setFixedHeight(28)
        self._analysis_month_force_btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._analysis_month_force_btn.setToolTip(
            "按当前策略重扫本月全部交易日：先扫到临时区、校验通过后才替换旧归档。")
        self._analysis_month_force_btn.clicked.connect(self._on_analysis_rescan_month)
        grid.addWidget(self._analysis_month_force_btn, 1, 4)

        # 最右：年度扫描（同一个按钮，跨两行；点击弹年份列表 → 年度补缺）
        self._analysis_year_scan_btn = QPushButton("年度扫描")
        self._analysis_year_scan_btn.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self._analysis_year_scan_btn.setToolTip(
            "选择年份后，按当前策略把该年缺的交易日补扫一遍（已有归档跳过）。")
        self._analysis_year_menu = QMenu(self._analysis_year_scan_btn)
        self._analysis_year_menu.aboutToShow.connect(self._fill_analysis_year_menu)
        self._analysis_year_menu.triggered.connect(self._on_analysis_year_menu_triggered)
        self._analysis_year_scan_btn.setMenu(self._analysis_year_menu)
        grid.addWidget(self._analysis_year_scan_btn, 0, 5, 2, 1)

        # 2~5 列（上一/日期/下一/扫描）上下共用同一列宽 → 按钮上下等宽对齐；
        # 这些列吃掉全部剩余宽度，两行占满中间栏（最右贴齐表格右缘）
        for _c in (1, 2, 3, 4):
            grid.setColumnStretch(_c, 1)
        self._analysis_grid = grid
        lay.addLayout(grid)

        # 状态行：只有一行 —— 日状态 / 月状态 / 年状态，不同时显示
        self._analysis_status_label = QLabel("")
        self._analysis_status_label.setStyleSheet(
            f"color:{self._theme_tokens_now()['text_muted']};")
        lay.addWidget(self._analysis_status_label)

        # 进度行：进度条 + 文字 + 取消（平时隐藏）
        prog_row = QHBoxLayout()
        prog_row.setSpacing(6)
        self._analysis_month_bar = QProgressBar()
        self._analysis_month_bar.setVisible(False)
        self._analysis_month_bar.setFixedHeight(12)
        self._analysis_month_bar.setTextVisible(False)
        self._analysis_month_bar.setMaximumWidth(140)
        prog_row.addWidget(self._analysis_month_bar)
        self._analysis_month_progress = QLabel("")
        prog_row.addWidget(self._analysis_month_progress, 1)
        self._analysis_month_cancel_btn = QPushButton("取消")
        self._analysis_month_cancel_btn.setVisible(False)
        self._analysis_month_cancel_btn.setFixedHeight(28)
        self._analysis_month_cancel_btn.clicked.connect(self._on_analysis_cancel_month)
        prog_row.addWidget(self._analysis_month_cancel_btn)
        lay.addLayout(prog_row)

        self._analysis_year_spin.currentTextChanged.connect(self._on_analysis_month_changed)
        self._analysis_month_combo.currentIndexChanged.connect(self._on_analysis_month_changed)
        # 上面「年+月」两个下拉的总宽 = 策略框宽度
        self._sync_analysis_month_picker_width()

        # 内容区：小日历弹窗（点📅弹出，选完自关）+ 分析表格（常驻占满）
        self._analysis_cal = QCalendarWidget()
        self._analysis_cal.setGridVisible(True)
        self._analysis_cal.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
        self._analysis_cal.setFixedSize(236, 224)
        self._analysis_cal.selectionChanged.connect(self._on_analysis_cal_date_selected)
        # 用 Qt.Tool + 无边框窗口替代 Qt.Popup：
        # Qt.Popup 隐藏后与后续模态对话框（如设置）交互会触发 Qt5Core
        # 内部 fail-fast 崩溃（0xC0000409），点设置秒退即此原因。
        self._analysis_cal_popup = QFrame(self, Qt.Tool | Qt.FramelessWindowHint)
        self._analysis_cal_popup.setAttribute(Qt.WA_StyledBackground, True)
        self._analysis_cal_popup.installEventFilter(self)
        self._style_analysis_cal_popup()
        _cal_lay = QVBoxLayout(self._analysis_cal_popup)
        _cal_lay.setContentsMargins(4, 4, 4, 4)
        _cal_lay.addWidget(self._analysis_cal)
        self._analysis_cal_popup.hide()
        body = QHBoxLayout()
        self._analysis_table = self._build_wl_table(columns=7, table_key="analysis")
        self._restore_analysis_column_widths()
        self._analysis_table.horizontalHeader().sectionResized.connect(
            self._on_analysis_column_resized)
        body.addWidget(self._analysis_table, 1)
        lay.addLayout(body, 1)
        self._analysis_marked_dates = set()
        return w

    def _style_analysis_cal_popup(self):
        """小日历弹窗背景/边框跟随当前主题（浅色/深色）。"""
        popup = getattr(self, "_analysis_cal_popup", None)
        if popup is None:
            return
        is_dark = get_setting(self._settings, "theme") == "深色"
        pb = "#1a1a2e" if is_dark else "#ffffff"
        pbd = "#30363d" if is_dark else "#d0d7de"
        popup.setStyleSheet(f"QFrame {{ background: {pb}; border: 1px solid {pbd}; border-radius: 4px; }}")

    def eventFilter(self, obj, ev):
        """小日历弹窗：失活或点击窗体外时自动收起（📅按钮本身除外）。"""
        popup = getattr(self, "_analysis_cal_popup", None)
        if popup is None:
            return super().eventFilter(obj, ev)
        if obj is popup and ev.type() == QEvent.WindowDeactivate:
            self._hide_cal_popup()
            return super().eventFilter(obj, ev)
        if ev.type() == QEvent.MouseButtonPress and popup.isVisible():
            # 点击位置在弹窗外 → 收起；点📅按钮本身不在此列(由切换逻辑处理)
            if not popup.geometry().contains(ev.globalPos()):
                btn = getattr(self, "_analysis_date_btn", None)
                on_btn = (btn is not None and btn.isVisible()
                          and btn.rect().contains(btn.mapFromGlobal(ev.globalPos())))
                if not on_btn:
                    self._hide_cal_popup()
        return super().eventFilter(obj, ev)

    def _install_cal_popup_filter(self):
        """弹窗显示期间安装应用级鼠标过滤：捕获任意位置鼠标按下，实现点窗体外收起。
        （装在主窗口上收不到子控件事件，必须装在 QApplication；隐藏即移除，
         避免窗口销毁时过滤仍挂在 QApplication 上导致原生访问冲突。）"""
        if not getattr(self, "_cal_popup_filter_installed", False):
            QApplication.instance().installEventFilter(self)
            self._cal_popup_filter_installed = True

    def _remove_cal_popup_filter(self):
        try:
            if not getattr(self, "_cal_popup_filter_installed", False):
                return
            popup = getattr(self, "_analysis_cal_popup", None)
            if popup is not None and popup.isVisible():
                return  # 弹窗又打开了（旧定时器），保留过滤
            QApplication.instance().removeEventFilter(self)
            self._cal_popup_filter_installed = False
        except RuntimeError:
            pass  # 窗口已销毁，Qt 会自动清理过滤

    def _hide_cal_popup(self):
        """收起小日历并移除应用级过滤（延迟到事件处理结束，避免过滤内自删）。"""
        popup = getattr(self, "_analysis_cal_popup", None)
        if popup is not None:
            popup.hide()
        QTimer.singleShot(0, self._remove_cal_popup_filter)

    def _on_analysis_toggle_calendar(self, checked):
        """📅 点击：在按钮下方弹出/收起小日历窗口。"""
        popup = getattr(self, "_analysis_cal_popup", None)
        if popup is not None:
            if popup.isVisible():
                self._hide_cal_popup()
            else:
                self._show_analysis_calendar_popup()

    def _show_analysis_calendar_popup(self):
        """弹出小日历：定位到按钮下方，保留归档日期加粗标记。"""
        popup = getattr(self, "_analysis_cal_popup", None)
        cal = getattr(self, "_analysis_cal", None)
        if popup is None or cal is None:
            return
        self._refresh_analysis_calendar_marks()
        cur = getattr(self, "_analysis_current_date", "")
        if len(cur) == 8:
            qd = QDate(int(cur[:4]), int(cur[4:6]), int(cur[6:8]))
            if cal.selectedDate() != qd:
                cal.setSelectedDate(qd)
        btn = getattr(self, "_analysis_date_btn", None)
        pos = btn.mapToGlobal(QPoint(0, btn.height() + 4)) if btn is not None else QPoint()
        popup.move(pos)
        self._install_cal_popup_filter()
        popup.show()

    def _analysis_panel_strategy(self) -> str:
        """当前分析面板选中的策略名（无则回退全局当前策略）。"""
        sname = getattr(self, "_analysis_strat_combo", None)
        sel = sname.currentText() if sname is not None else ""
        if not sel and self._current_strategy:
            sel = self._current_strategy.name
        return sel

    def _refresh_analysis_dates(self, keep_current=False):
        """刷新面板策略的归档日期列表、日历标记并加载目标日期。"""
        from engine.history_archive import list_dates_with_records
        sname = self._analysis_panel_strategy()
        self._analysis_dates = list_dates_with_records(self._analysis_base_dir, sname) if sname else []
        self._refresh_analysis_calendar_marks()
        if keep_current and getattr(self, "_analysis_current_date", ""):
            if self._analysis_current_date in self._analysis_dates:
                self._on_analysis_date_clicked(self._analysis_current_date)
                return
        self._analysis_date_idx = len(self._analysis_dates) - 1 if self._analysis_dates else -1
        if self._analysis_date_idx >= 0:
            self._on_analysis_date_clicked(self._analysis_dates[self._analysis_date_idx])
        else:
            today = QDate.currentDate()
            self._analysis_current_date = today.toString("yyyyMMdd")
            self._set_analysis_date_text(self._analysis_current_date)
            self._analysis_month_view = False
            self._analysis_table.setRowCount(0)
            self._analysis_table.setHorizontalHeaderLabels(["代码", "名称", "板块", "策略", "日期", "三日收益", "评分"])
            self._status.showMessage("当前策略无历史归档")
            cal = getattr(self, "_analysis_cal", None)
            if cal is not None:
                cal.setSelectedDate(today)
            btn = getattr(self, "_analysis_scan_btn", None)
            if btn is not None:
                btn.setEnabled(True)
            self._set_analysis_status("该策略无归档记录")
        self._update_status()
        try:
            self._refresh_analysis_month_stats()
        except Exception:
            pass

    def _refresh_analysis_calendar_marks(self):
        """把有归档的日期在日历上加粗标色（先清旧标记）。"""
        cal = getattr(self, "_analysis_cal", None)
        if cal is None:
            return
        for d in getattr(self, "_analysis_marked_dates", set()):
            cal.setDateTextFormat(d, QTextCharFormat())
        from PyQt5.QtGui import QColor
        marked = set()
        fmt = QTextCharFormat()
        fmt.setFontWeight(QFont.Bold)
        fmt.setForeground(QColor(190, 110, 20))
        for ds in self._analysis_dates:
            qd = QDate(int(ds[:4]), int(ds[4:6]), int(ds[6:8]))
            if qd.isValid():
                cal.setDateTextFormat(qd, fmt)
                marked.add(qd)
        self._analysis_marked_dates = marked

    def _on_analysis_strategy_changed(self, sname):
        """分析面板切换策略：刷新该策略的归档日期与日历标记。"""
        if sname:
            self._refresh_analysis_dates()

    def _on_analysis_cal_date_selected(self):
        """日历点选日期：读归档秒开（无归档则提示 + 可扫描该日），选完自动收起。"""
        cal = getattr(self, "_analysis_cal", None)
        if cal is None:
            return
        ds = cal.selectedDate().toString("yyyyMMdd")
        if ds == getattr(self, "_analysis_current_date", ""):
            self._hide_cal_popup()
            return
        self._on_analysis_date_clicked(ds)
        self._hide_cal_popup()

    def _on_analysis_scan_day(self):
        """无归档日期按需后台扫描当前面板策略该日并落归档；已归档则确认后覆盖。"""
        sname = self._analysis_panel_strategy()
        strategy = self._strategies.get(sname) if sname else None
        date_str = getattr(self, "_analysis_current_date", "")
        if not strategy or not date_str:
            return
        strategy = self._reload_analysis_strategy(sname) or strategy
        strategy_hash = self._analysis_strategy_hash(strategy)
        if date_str in getattr(self, "_analysis_dates", []):
            ret = QMessageBox.question(
                self, "确认覆盖",
                f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]} 已有归档，"
                "重新扫描将覆盖该日分析结果，是否继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                self._log("[分析] 已取消覆盖扫描")
                return
        btn = getattr(self, "_analysis_scan_btn", None)
        if btn is not None:
            btn.setEnabled(False)
            btn.setText("扫描中...")
        self._log(f"[分析] 开始扫描 {sname} {date_str} ...")

        class _AnalysisScanThread(SafeWorker):
            sig_done = pyqtSignal(str, int)
            sig_log = pyqtSignal(str)

            def __init__(self, scheduler, strategy, date_str, strategy_hash,
                         archive_root=""):
                super().__init__()
                self.scheduler = scheduler
                self.strategy = strategy
                self.date_str = date_str
                self.strategy_hash = strategy_hash
                self.archive_root = archive_root

            def _run(self):
                try:
                    _kw = {}
                    if self.archive_root:
                        _kw["archive_root"] = self.archive_root
                    n = self.scheduler.run_screen_for_date(
                        self.strategy, self.date_str,
                        log_callback=lambda m: self.sig_log.emit(m),
                        strategy_hash=self.strategy_hash, **_kw)
                except Exception as e:
                    self.sig_log.emit(f"[分析] 异常: {e}")
                    n = 0
                self.sig_done.emit(self.date_str, n)

        import tempfile as _tempfile
        try:
            os.makedirs(self._analysis_base_dir, exist_ok=True)
            stage_root = _tempfile.mkdtemp(
                prefix=".analysis_day_", dir=self._analysis_base_dir)
        except Exception as e:
            self._log(f"[分析] 单日临时目录创建失败，已取消：{e}")
            if btn is not None:
                btn.setEnabled(True)
                btn.setText("扫描该日")
            return
        self._analysis_day_stage = {
            "root": stage_root, "date": date_str, "sname": sname, "hash": strategy_hash}
        self._analysis_scan_thread = _AnalysisScanThread(
            self.scheduler, strategy, date_str, strategy_hash,
            archive_root=stage_root)
        if self._track_task("分析扫描", kind="analysis", weight=2, thread=self._analysis_scan_thread) is None:
            if btn is not None:
                btn.setEnabled(True)
            if getattr(self, "_analysis_mode", False):
                try:
                    self._refresh_analysis_dates(keep_current=True)
                except Exception:
                    pass
            self._cleanup_analysis_day_stage()
            self._log("[分析] 已有重任务在运行，本次扫描取消，请稍后再试")
            return
        self._analysis_scan_thread.sig_log.connect(self._log)
        self._analysis_scan_thread.sig_done.connect(self._on_analysis_scan_done)
        self._analysis_scan_thread.start()

    def _on_analysis_scan_done(self, date_str, n):
        """扫描该日完成：校验临时区 → 与旧归档一致则不替换，否则替换；失败保留原归档。"""
        btn = getattr(self, "_analysis_scan_btn", None)
        if btn is not None:
            btn.setEnabled(True)
        stage = getattr(self, "_analysis_day_stage", None)
        if stage is not None:
            ok, why = self._validate_analysis_day_stage(stage, date_str, n)
            if ok:
                try:
                    if self._analysis_day_archive_equals(stage, date_str):
                        self._log(f"[分析] {date_str} 校验通过：结果与现有归档一致，无需替换")
                    else:
                        self._commit_analysis_day_stage(stage, date_str)
                        self._log(f"[分析] {date_str} 校验通过：已替换该日归档")
                except Exception as e:
                    ok, why = False, f"替换该日归档失败：{e}"
            self._cleanup_analysis_day_stage()
            if not ok:
                self._log(f"[分析] {date_str} 扫描校验未通过，已保留原归档：{why}")
                self._set_analysis_status(
                    f"{date_str[4:6]}-{date_str[6:8]} 扫描未通过校验：{why}")
                return
        self._log(f"[分析] {date_str} 扫描完成: {n} 只")
        if getattr(self, "_analysis_mode", False):
            self._refresh_analysis_dates(keep_current=True)

    def _cleanup_analysis_day_stage(self):
        stage = getattr(self, "_analysis_day_stage", None)
        if stage:
            root = stage.get("root") or ""
            if root and os.path.isdir(root):
                try:
                    import shutil as _sh
                    _sh.rmtree(root, ignore_errors=True)
                except Exception:
                    pass
        self._analysis_day_stage = None

    def _validate_analysis_day_stage(self, stage, date_str, n):
        """校验单日临时归档：文件存在、条数与本次命中一致、策略指纹一致（0 命中合法）。"""
        from engine.history_archive import analysis_records_count, load_analysis_meta
        root = stage.get("root") or ""
        sname = stage.get("sname") or ""
        h = stage.get("hash") or ""
        cnt = analysis_records_count(root, sname, date_str)
        if cnt is None:
            return False, "新归档未生成"
        if int(cnt) != int(n or 0):
            return False, f"归档条数 {cnt} ≠ 本次命中 {n}"
        meta = load_analysis_meta(root, sname, date_str) or {}
        if h and str(meta.get("strategy_hash") or "") != h:
            return False, "策略指纹不一致"
        return True, ""

    def _analysis_day_archive_equals(self, stage, date_str):
        """新结果与现有该日归档是否一致（一致 → 不需要替换）。"""
        from engine.history_archive import _date_dir, load_analysis_meta
        import json
        sname = stage.get("sname") or ""
        root = stage.get("root") or ""

        def _read(p):
            if not os.path.exists(p):
                return None
            try:
                with open(p, encoding="utf-8") as fh:
                    return json.load(fh)
            except Exception:
                return None

        old = _read(os.path.join(_date_dir(self._analysis_base_dir, sname, date_str), "分析.json"))
        new = _read(os.path.join(_date_dir(root, sname, date_str), "分析.json"))
        if old is None or new is None or old != new:
            return False
        om = load_analysis_meta(self._analysis_base_dir, sname, date_str) or {}
        nm = load_analysis_meta(root, sname, date_str) or {}
        return str(om.get("strategy_hash") or "") == str(nm.get("strategy_hash") or "")

    def _commit_analysis_day_stage(self, stage, date_str):
        from engine.history_archive import _date_dir
        import shutil as _sh
        sname = stage.get("sname") or ""
        root = stage.get("root") or ""
        src = _date_dir(root, sname, date_str)
        dst = _date_dir(self._analysis_base_dir, sname, date_str)
        if not os.path.isdir(src):
            raise RuntimeError("临时归档不存在")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(dst):
            _sh.rmtree(dst, ignore_errors=True)
        _sh.move(src, dst)

    def _on_analysis_scan_month(self):
        """扫描本月（补缺）：只扫还没归档的交易日。"""
        self._start_analysis_month_scan(force=False)

    def _on_analysis_rescan_month(self):
        """重扫本月（覆盖）：先确认将覆盖的归档，再按当前策略全量重扫。"""
        year = self._analysis_year_spin.value()
        month = self._analysis_month_combo.currentIndex() + 1
        st = self._analysis_month_archive_stats(year, month)
        archived = int(st.get("archived") or 0)
        hits = int(st.get("hits") or 0)
        if archived > 0:
            ans = QMessageBox.question(
                self, "重扫本月（覆盖）",
                f"将覆盖 {year}-{month:02d} 的 {archived} 天归档（现有 {hits} 条命中），"
                "按当前策略重新计算。\n此操作不可撤销，是否继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
        self._start_analysis_month_scan(force=True)

    def _start_analysis_month_scan(self, force=False):
        """扫描本月交易日（补缺 / 覆盖重扫）：后台线程 + 可取消 + 逐日日志/进度。"""
        sname = self._analysis_panel_strategy()
        strategy = self._strategies.get(sname) if sname else None
        if not strategy:
            self._log(f"[分析] 扫描本月交易日：没有找到策略「{sname or '（未选择）'}」，"
                      "请先在左侧策略下拉里选择策略")
            self._set_analysis_status(f"未选择策略，无法扫描")
            QMessageBox.information(self, "没有可用策略",
                                    "分析面板还没有选中策略。\n\n"
                                    "请先在「策略」下拉框里选一个策略，再来扫描本月交易日。")
            return
        th = getattr(self, "_analysis_month_thread", None)
        if th is not None and th.isRunning():
            self._log("[分析] 上一次本月扫描还在运行，本次点击忽略")
            return
        year = self._analysis_year_spin.value()
        month = self._analysis_month_combo.currentIndex() + 1
        strategy = self._reload_analysis_strategy(sname) or strategy
        strategy_hash = self._analysis_strategy_hash(strategy)
        inconsistent = (self._analysis_month_inconsistent_dates(sname, year, month, strategy)
                        if strategy_hash else {})
        force_all = bool(force)
        if force_all:
            inconsistent = {}
        if inconsistent:
            # 紧凑确认框：日期过多时也保持小尺寸（滚动查看，不再撑满整屏）
            date_text = "、".join(
                f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}" + (f"(归档于 {at})" if at else "")
                for ds, at in inconsistent.items())
            dlg = QDialog(self)
            dlg.setWindowTitle("策略已变更")
            dlg.setMinimumWidth(400)
            dlg.setMaximumWidth(560)
            v = QVBoxLayout(dlg)
            msg = QLabel(
                f"“{sname}”本月有 {len(inconsistent)} 天归档与当前策略不一致，"
                "其余一致归档保留。\n仅重新扫描以下日期，是否继续？")
            msg.setWordWrap(True)
            v.addWidget(msg)
            dates_label = QLabel(date_text)
            dates_label.setWordWrap(True)
            dates_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            scroll = QScrollArea(dlg)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setMinimumHeight(48)
            scroll.setMaximumHeight(108)
            scroll.setWidget(dates_label)
            v.addWidget(scroll)
            h = QHBoxLayout()
            h.addStretch(1)
            ok_btn = QPushButton("重新扫描", dlg)
            cancel_btn = QPushButton("取消", dlg)
            cancel_btn.setDefault(True)  # 回车默认取消，与原先 QMessageBox 默认 No 一致
            ok_btn.clicked.connect(dlg.accept)
            cancel_btn.clicked.connect(dlg.reject)
            h.addWidget(ok_btn)
            h.addWidget(cancel_btn)
            v.addLayout(h)
            if dlg.exec_() != QDialog.Accepted:
                self._log("[分析] 已取消不一致日期重扫，归档保持不变")
                return
        # 重扫本月：先扫到临时区，校验通过后才替换旧归档（失败/取消保留原归档）
        stage_root = ""
        if force_all:
            import tempfile as _tempfile
            try:
                os.makedirs(self._analysis_base_dir, exist_ok=True)
                stage_root = _tempfile.mkdtemp(
                    prefix=".analysis_rescan_", dir=self._analysis_base_dir)
            except Exception as e:
                self._log(f"[分析] 重扫临时目录创建失败，已取消：{e}")
                return
            self._analysis_month_stage = {
                "root": stage_root, "year": year, "month": month,
                "sname": sname, "hash": strategy_hash}
        self._analysis_month_cancel_event = threading.Event()
        self._analysis_month_sum_btn.setEnabled(False)
        self._analysis_month_force_btn.setEnabled(False)
        self._analysis_year_scan_btn.setEnabled(False)
        self._analysis_month_cancel_btn.setVisible(True)
        self._analysis_month_cancel_btn.setEnabled(True)
        self._analysis_month_progress.setText("准备中...")
        self._analysis_month_bar.setVisible(True)
        self._analysis_month_bar.setRange(0, 0)     # 还不知道总数：先忙碌动画
        self._analysis_month_bar.setValue(0)
        overwrite_dates = set(inconsistent)
        if force_all:
            self._log(f"[分析] 全量重扫 {sname} {year}-{month:02d}：本月已归档日期也会按当前策略覆盖")
        if overwrite_dates:
            self._log(f"[分析] 开始重扫 {sname} {year}-{month:02d} 的 "
                      f"{len(overwrite_dates)} 天不一致归档（保留一致归档，不整月全量重扫）...")
        else:
            self._log(f"[分析] 开始扫描本月交易日 {year}-{month:02d}（跳过未来/非交易日/已归档）...")

        self._analysis_month_thread = _AnalysisMonthThread(
            self.scheduler, strategy, year, month, self._analysis_month_cancel_event,
            strategy_hash=strategy_hash, force_overwrite=force_all,
            overwrite_dates=overwrite_dates, archive_root=stage_root)
        if self._track_task("分析本月", kind="analysis", weight=2, thread=self._analysis_month_thread) is None:
            self._analysis_month_sum_btn.setEnabled(True)
            self._analysis_month_force_btn.setEnabled(True)
            self._analysis_year_scan_btn.setEnabled(True)
            self._analysis_month_cancel_btn.setVisible(False)
            self._analysis_month_progress.setText("")
            self._analysis_month_bar.setVisible(False)
            self._log("[分析] 已有重任务在运行，本次扫描取消，请稍后再试")
            QMessageBox.information(self, "正在忙",
                                    "当前已有下载/扫描等重任务在运行，本月扫描先取消了。\n\n"
                                    "等它跑完再点一次「本月汇总」即可。")
            self._cleanup_analysis_month_stage()
            return
        self._analysis_month_thread.sig_log.connect(self._log)
        self._analysis_month_thread.sig_progress.connect(self._on_analysis_month_progress)
        self._analysis_month_thread.sig_done.connect(self._on_analysis_month_done)
        self._analysis_month_thread.start()

    def _on_analysis_month_progress(self, idx, total, ds):
        lbl = getattr(self, "_analysis_month_progress", None)
        if lbl is not None:
            lbl.setText(f"正在扫描 {ds[:4]}-{ds[4:6]}-{ds[6:8]}（{idx}/{total}）")
        bar = getattr(self, "_analysis_month_bar", None)
        if bar is not None:
            bar.setRange(0, max(1, int(total or 0)))
            bar.setValue(int(idx or 0))

    def _on_analysis_cancel_month(self):
        """取消本月扫描（线程在当日结束后停止）。"""
        ev = getattr(self, "_analysis_month_cancel_event", None)
        if ev is not None:
            ev.set()
        yev = getattr(self, "_analysis_year_cancel_event", None)
        if yev is not None:
            yev.set()
        self._log("[分析] 已请求取消本月扫描，将在当前日结束后停止...")
        btn = getattr(self, "_analysis_month_cancel_btn", None)
        if btn is not None:
            btn.setEnabled(False)

    def _on_analysis_month_done(self, stats):
        # 重扫（临时区）→ 校验 → 通过才替换旧归档；失败/取消保留原归档
        stage = getattr(self, "_analysis_month_stage", None)
        stage_failed = False
        if stage is not None:
            ok, why = self._validate_analysis_month_stage(stats, stage)
            if ok:
                try:
                    if not self._commit_analysis_month_stage(stage, stats):
                        ok, why = False, "写入新归档失败"
                except Exception as e:
                    ok, why = False, f"替换旧归档失败：{e}"
            self._cleanup_analysis_month_stage(stage)
            if ok:
                self._log("[分析] 重扫校验通过：已用新结果替换原归档")
            else:
                stage_failed = True
                self._log(f"[分析] 重扫校验未通过，已保留原归档：{why}")
                self._set_analysis_status(f"重扫未通过校验，已保留原归档：{why}")
        btn = getattr(self, "_analysis_month_sum_btn", None)
        if btn is not None:
            btn.setEnabled(True)
        fb = getattr(self, "_analysis_month_force_btn", None)
        if fb is not None:
            fb.setEnabled(True)
        yb = getattr(self, "_analysis_year_scan_btn", None)
        if yb is not None:
            yb.setEnabled(True)
        bar = getattr(self, "_analysis_month_bar", None)
        if bar is not None:
            bar.setVisible(False)
        cb = getattr(self, "_analysis_month_cancel_btn", None)
        if cb is not None:
            cb.setVisible(False)
            cb.setEnabled(True)
        lbl = getattr(self, "_analysis_month_progress", None)
        if lbl is not None:
            lbl.setText("完成: 扫描 {} 天 / 入选 {} 只".format(
                stats.get("scanned", 0), stats.get("total", 0)))
        self._log("[分析] 本月扫描完成: 扫描 {} 天 / 入选 {} 只 / 跳过已归档 {} / "
                  "非交易日 {} / 未来 {}".format(
                      stats.get("scanned", 0), stats.get("total", 0),
                      stats.get("skipped", 0), stats.get("nontrade", 0),
                      stats.get("future", 0)))
        extra = []
        if stats.get("nodata"):
            extra.append("本地数据不足跳过 {} 天（先做数据维护再重扫）".format(stats["nodata"]))
        if stats.get("stale"):
            extra.append("空档归档重扫 {} 天".format(stats["stale"]))
        if extra:
            self._log("[分析] " + "，".join(extra))
        # 一天都没真扫 → 把原因摆到状态栏并弹窗说明（否则「秒完成、扫描 0 天」很像是坏了）
        reason = analysis_month_noop_reason(stats)
        if reason and not stage_failed:
            self._log("[分析] " + reason.replace("\n", " "))
            self._set_analysis_status(reason.split("\n")[0])
            if self.isVisible() and not os.environ.get("PYTEST_CURRENT_TEST"):
                QMessageBox.information(self, "本月没有实际扫描", reason)
        # 结果行数超限 → 提示分批/仅保留统计，避免一次加载过多拖慢界面
        hint = month_rows_hint(stats.get("total", 0))
        if hint:
            self._log(f"[分析] {hint}")
            self._status.showMessage(hint)
        if stage_failed:
            return
        if getattr(self, "_analysis_mode", False):
            self._refresh_analysis_dates(keep_current=True)
        try:
            self._refresh_analysis_month_stats()
        except Exception:
            pass
        # 扫完本月 → 自动切到「本月汇总」看结果
        if (int(stats.get("scanned") or 0) > 0
                and getattr(self, "_analysis_mode", False)):
            try:
                self._show_analysis_month_summary()
            except Exception:
                pass

    # ── 重扫本月：临时区 → 校验 → 替换 ──────────────────────────────
    def _cleanup_stale_analysis_stage_dirs(self):
        """启动时清理上次异常退出残留的重扫临时区（.analysis_rescan_* / .analysis_day_*）。"""
        try:
            base = self._analysis_base_dir
            if not base or not os.path.isdir(base):
                return
            stale = []
            for name in os.listdir(base):
                if not (name.startswith(".analysis_rescan_")
                        or name.startswith(".analysis_day_")):
                    continue
                if os.path.isdir(os.path.join(base, name)):
                    stale.append(name)
            for name in stale:
                import shutil as _sh
                _sh.rmtree(os.path.join(base, name), ignore_errors=True)
            if stale:
                self._log(f"[分析] 已清理上次残留的重扫临时区 {len(stale)} 个")
        except Exception:
            pass

    HOUSEKEEPING_INTERVAL_MS = 6 * 60 * 60 * 1000

    def _init_housekeeping_timer(self):
        """每 6 小时清一次磁盘残留；启动时另有 _cleanup_stale_analysis_stage_dirs 清临时区。"""
        try:
            from PyQt5.QtCore import QTimer
            self._housekeeping_timer = QTimer(self)
            self._housekeeping_timer.timeout.connect(self._housekeeping_tick)
            self._housekeeping_timer.start(self.HOUSEKEEPING_INTERVAL_MS)
            QTimer.singleShot(5000, self._housekeeping_tick)   # 启动后补一次（等界面出来）
        except Exception:
            pass

    def _housekeeping_tick(self):
        """清理旧日志 / 超龄分析临时区 / 超龄 .tmp。程序长时间开着也能自动收敛磁盘占用。"""
        if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
            return {}
        try:
            from engine.housekeeping import run_housekeeping
            active = []
            for key in ("_analysis_month_stage", "_analysis_day_stage"):
                st = getattr(self, key, None)
                if st and st.get("root"):
                    active.append(st["root"])
            log_dir = os.path.join(str(ROOT_DIR), "logs")
            data_dir = os.path.join(str(ROOT_DIR), "data")
            res = run_housekeeping(self._analysis_base_dir, log_dir, data_dir,
                                   active_stage_roots=active)
            if res.get("staged") or res.get("logs") or res.get("tmp"):
                self._log(
                    f"[清理] 定时清理：分析临时区 {res.get('staged', 0)} 个 / "
                    f"旧日志 {res.get('logs', 0)} 个（{res.get('log_bytes', 0) / 1048576:.1f} MB） / "
                    f"残留 .tmp {res.get('tmp', 0)} 个")
            return res
        except Exception as e:
            try:
                self._log(f"[清理] 定时清理失败: {e}")
            except Exception:
                pass
            return {}

    def _cleanup_analysis_month_stage(self, stage=None):
        stage = stage if stage is not None else getattr(self, "_analysis_month_stage", None)
        if not stage:
            return
        root = stage.get("root") or ""
        if root and os.path.isdir(root):
            try:
                import shutil as _sh
                _sh.rmtree(root, ignore_errors=True)
            except Exception:
                pass
        self._analysis_month_stage = None

    def _validate_analysis_month_stage(self, stats, stage):
        """校验重扫临时区。返回 (ok, 失败原因)。"""
        from engine.history_archive import load_analysis_meta, analysis_records_count
        sname = stage.get("sname") or ""
        h = stage.get("hash") or ""
        stage_root = stage.get("root") or ""
        err = stats.get("error")
        if err:
            return False, f"扫描异常：{err}"
        total_days = int(stats.get("total_days") or 0)
        scanned = int(stats.get("scanned") or 0)
        if scanned != total_days:
            return False, f"应扫 {total_days} 天，实际扫了 {scanned} 天（可能被取消）"
        if int(stats.get("nodata") or 0) > 0:
            return False, f"本地数据不足 {stats.get('nodata')} 天"
        total = int(stats.get("total") or 0)
        if total <= 0:
            return False, "月度 0 命中，说明结果有问题"
        days = stats.get("days") or {}
        if len(days) != total_days:
            return False, f"归档天数 {len(days)} ≠ 应扫 {total_days} 天"
        try:
            if sum(int(v or 0) for v in days.values()) != total:
                return False, "逐日命中合计与总数不一致"
        except Exception:
            return False, "逐日命中数据异常"
        bad = []
        for ds, n in days.items():
            m = load_analysis_meta(stage_root, sname, ds) or {}
            if str(m.get("strategy_hash") or "") != h:
                bad.append(str(ds))
                continue
            if not str(m.get("data_date") or ""):
                bad.append(str(ds))
                continue
            cnt = analysis_records_count(stage_root, sname, ds)
            if cnt is None or int(cnt) != int(n or 0):
                bad.append(str(ds))
        if bad:
            return False, "归档校验不通过：" + "、".join(bad[:5])
        return True, ""

    def _commit_analysis_month_stage(self, stage, stats):
        """验证通过后：删除当月旧归档，把临时区的新归档搬入。"""
        from engine.history_archive import list_dates_with_analysis_records, _date_dir
        import shutil as _sh
        base = self._analysis_base_dir
        sname = stage.get("sname") or ""
        stage_root = stage.get("root") or ""
        year = int(stage.get("year") or 0)
        month = int(stage.get("month") or 0)
        prefix = "%04d%02d" % (year, month)
        days = sorted((stats.get("days") or {}).keys())
        # 先确认临时区的目录都在，再动旧的
        for ds in days:
            if not os.path.isdir(_date_dir(stage_root, sname, ds)):
                return False
        old = [d for d in list_dates_with_analysis_records(base, sname)
               if str(d).startswith(prefix)]
        for ds in old:
            _sh.rmtree(_date_dir(base, sname, ds), ignore_errors=True)
        for ds in days:
            src = _date_dir(stage_root, sname, ds)
            dst = _date_dir(base, sname, ds)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.isdir(dst):
                _sh.rmtree(dst, ignore_errors=True)
            _sh.move(src, dst)
        return True

    def _archive_scan_to_disk(self):
        """手动/盘中扫描完成后按策略落「盘中」归档（不覆盖盘后预筛选「预选」）。"""
        try:
            if getattr(self, "_cancel_event", None) and self._cancel_event.is_set():
                return  # 用户取消，不写归档
            strategy = getattr(self, "_current_strategy", None)
            sname = getattr(strategy, "name", "") if strategy else ""
            date_str = getattr(self, "_last_scan_date", "")
            if not sname or not date_str:
                return
            from engine.history_archive import archive_daily
            records = []
            for s in getattr(self, "_all_signals", []) or []:
                records.append({
                    "code": s.code, "name": s.name, "tag": s.tag,
                    "market": s.market,
                    "pct_chg": getattr(s, "pct_chg", 0),
                    "score": getattr(s, "score", 0),
                    "strategy": sname,
                    "date": getattr(s, "date", "") or date_str,
                })
            archive_daily(self._analysis_base_dir, sname, "盘中", records, date_str)
            self._log(f"[扫描] 已归档 {len(records)} 只到 {date_str} 盘中记录")
        except Exception as e:
            self._log(f"[扫描] 归档失败: {e}")

    @property
    def _analysis_base_dir(self):
        """归档根目录：与调度器一致取数据目录的上级，避免依赖启动时的 CWD。"""
        p = self.provider
        for attr in ("data_dir", "tdx_path"):
            v = getattr(p, attr, None)
            if v:
                return os.path.dirname(str(v))
        local = getattr(p, "_local", None)
        if local is not None:
            v = getattr(local, "tdx_path", None)
            if v:
                return os.path.dirname(str(v))
        return "."

    def _show_bottom_panel(self, mode):
        """Toggle 中栏底部面板。

        - 自选：底部割裂（在扫描面板下方展开）；
        - 每日推送：覆盖中间栏的弹层（不再挤压扫描面板）。
        """
        if mode is None or mode == getattr(self, "_bottom_mode", None):
            self._bottom_mode = None
            self._center_overlay_stack.setCurrentWidget(self._center_v_splitter)
            self._center_v_splitter.setSizes([1, 0])
            self._btn_daily_push.setChecked(False)
            self._wl_btn.setChecked(False)
            return
        if mode == "daily_push" or mode == "prescreen":
            self._wl_btn.setChecked(False)
        elif mode == "watchlist":
            self._btn_daily_push.setChecked(False)
        self._exit_turnover_mode()
        self._exit_analysis_mode()
        self._bottom_mode = mode
        if mode == "watchlist":
            self._center_overlay_stack.setCurrentWidget(self._center_v_splitter)
            self._bottom_stack.setCurrentWidget(self._wl_table)
            self._populate_wl_table()
            self._resize_center_bottom_pane()
        elif mode == "daily_push":
            self._center_overlay_stack.setCurrentWidget(self._daily_push_panel)
            self._daily_push_panel.refresh()
        elif mode == "prescreen":
            # 兼容内部旧入口：不再作为按钮入口，仅保留数据表行为
            self._center_overlay_stack.setCurrentWidget(self._center_v_splitter)
            self._bottom_stack.setCurrentWidget(self._wl_table)
            self._resize_center_bottom_pane()
            self._run_prescreen()

    def _resize_center_bottom_pane(self):
        """展开中栏底部割裂面板（自选/预筛选共用）。"""
        sz = self._center_v_splitter.height()
        if sz > 0:
            ratio = self._BOTTOM_PANEL_TOP_RATIO
            self._center_v_splitter.setSizes([int(sz * ratio), int(sz * (1 - ratio))])

    def _close_bottom_panel(self):
        """关闭底部共享面板（每日推送/自选）。"""
        self._bottom_mode = None
        self._center_overlay_stack.setCurrentWidget(self._center_v_splitter)
        self._center_v_splitter.setSizes([1, 0])
        self._btn_daily_push.setChecked(False)
        self._wl_btn.setChecked(False)

    def _enter_analysis_mode(self):
        """进入顶部分析视图：隐藏扫描表格/标签行，显示分析视图。"""
        self._exit_turnover_mode()
        if getattr(self, "_analysis_mode", False):
            return
        prev_right = self._main_splitter_right_width()
        prev_center = self._main_splitter_center_width()
        self._analysis_mode = True
        self._tag_row_widget.setVisible(False)
        self._scan_table.setVisible(False)
        self._analysis_view.setVisible(True)
        self._init_analysis_panel()
        QTimer.singleShot(0, lambda: self._pin_kline_width_after_toggle(prev_right, prev_center))

    def _exit_analysis_mode(self):
        """退出顶部分析视图：恢复扫描表格/标签行。"""
        if not getattr(self, "_analysis_mode", False):
            return
        prev_right = self._main_splitter_right_width()
        prev_center = self._main_splitter_center_width()
        self._analysis_mode = False
        self._analysis_view.setVisible(False)
        self._scan_table.setVisible(True)
        self._tag_row_widget.setVisible(True)
        self._btn_analysis.setChecked(False)
        self._hide_cal_popup()
        self._set_analysis_status("")
        # 月扫仍在跑 → 请求取消（线程在日边界退出，避免后台持续写盘）
        th = getattr(self, "_analysis_month_thread", None)
        ev = getattr(self, "_analysis_month_cancel_event", None)
        if ev is not None and th is not None and th.isRunning():
            ev.set()
            self._log("[分析] 已退出分析视图，本月扫描将在当日结束后停止")
        yth = getattr(self, "_analysis_year_thread", None)
        yev = getattr(self, "_analysis_year_cancel_event", None)
        if yev is not None and yth is not None and yth.isRunning():
            yev.set()
            self._log("[分析] 已退出分析视图，年度扫描将在当前日结束后停止")
        QTimer.singleShot(0, lambda: self._pin_kline_width_after_toggle(prev_right, prev_center))


    def _on_analysis_toggled(self, checked):
        """📈 分析按钮：切换顶部分析视图。"""
        if checked:
            self._close_bottom_panel()
            self._enter_analysis_mode()
        else:
            self._exit_analysis_mode()

    def _populate_wl_table(self):
        """Fill bottom table with watchlist stocks."""
        self._wl_table.setHorizontalHeaderLabels(["代码", "名称", "市场", "自选日期", "三日涨跌幅"])
        self._restore_wl_column_widths()
        self._wl_table.setRowCount(0)
        wl = self._watchlist
        if not wl:
            self._finish_table_fill(self._wl_table)
            return
        self._wl_table.setSortingEnabled(False)      # 逐行插入期间不能被排序打乱
        items = sorted(wl.items(), key=lambda x: x[0]) if isinstance(wl, dict) else [(c, "") for c in sorted(wl)]
        nm = self.provider.get_stock_name_map() if hasattr(self.provider, "get_stock_name_map") else {}
        fwd_missing = []
        fwd_items = {}
        for code, date_str in items:
            row = self._wl_table.rowCount()
            self._wl_table.insertRow(row)
            self._wl_table.setItem(row, 0, self._centered_item(code))
            self._wl_table.setItem(row, 1, self._centered_item(nm.get(code, code)))
            mkt = "沪" if code.startswith("6") else "深"
            self._wl_table.setItem(row, 2, self._centered_item(mkt))
            self._wl_table.setItem(row, 3, self._centered_item(str(date_str) if date_str else ""))
            fwd_date = str(date_str or "")
            found, ret = self._get_cached_fwd(code, fwd_date)
            ret_item = self._make_fwd_item(ret)
            if not found and fwd_date:
                fwd_missing.append((code, fwd_date))
                fwd_items[(code, fwd_date)] = ret_item
            self._wl_table.setItem(row, 4, ret_item)
        self._request_fwd_async(fwd_missing, {"numeric": False, "items": fwd_items})
        self._finish_table_fill(self._wl_table)

    def _run_prescreen(self):
        """展示今日预筛选结果；无缓存时按配置的多策略后台执行盘后预筛选。"""
        today = datetime.now().strftime("%Y%m%d")
        cache_date = getattr(self, "_post_market_date", "")
        if cache_date == today:
            self._pre_cache = self._post_market_signals
            self._populate_pre_table()
            self._log("[预筛选] 使用今日调度器缓存结果")
            return
        self._log("[预筛选] 正在按配置策略扫描候选池（不含止跌）...")
        self._prescreen_worker = PreScreenWorker(self.scheduler)
        if self._track_task("盘后预筛选", kind="prefilter", weight=2, thread=self._prescreen_worker) is None:
            self._log("[预筛选] 已有重任务在运行，本次预筛选取消，请稍后再试")
            return
        self._prescreen_worker.sig_done.connect(lambda: self._on_prescreen_done())
        self._prescreen_worker.sig_log.connect(self._log)
        self._prescreen_worker.start()

    def _on_prescreen_done(self):
        self._prescreen_worker = None
        self._pre_cache = getattr(self, "_post_market_signals", [])
        self._log(f"[预筛选] 完成: {len(self._pre_cache)} 只候选")
        self._populate_pre_table()

    def _populate_pre_table(self):
        """Fill bottom table with prescreen results."""
        self._wl_table.setHorizontalHeaderLabels(["代码", "名称", "市场", "策略", "预筛选日期"])
        self._restore_wl_column_widths()
        self._wl_table.setRowCount(0)
        results = getattr(self, "_pre_cache", None)
        if not results:
            self._finish_table_fill(self._wl_table)
            return
        self._wl_table.setSortingEnabled(False)
        for sig in results:
            row = self._wl_table.rowCount()
            self._wl_table.insertRow(row)
            _it = self._centered_item(sig.code); _it.setData(Qt.UserRole, sig); self._wl_table.setItem(row, 0, _it)
            self._wl_table.setItem(row, 1, self._centered_item(sig.name))
            mkt = "沪" if sig.code.startswith("6") else "深"
            self._wl_table.setItem(row, 2, self._centered_item(mkt))
            sname = sig.meta.get("strategy", "") if isinstance(sig.meta, dict) else ""
            if not sname and self._current_strategy:
                sname = self._current_strategy.name
            self._wl_table.setItem(row, 3, self._centered_item(sname))
            self._wl_table.setItem(row, 4, self._centered_item(sig.date))
        self._finish_table_fill(self._wl_table)

    def _setup_inapp_crash_handler(self):
        import traceback
        _log_ref = self._log
        def _hook(exc_type, exc_value, exc_tb):
            tb_str = ''.join(traceback.format_exception(exc_type, exc_value, exc_tb))
            for line in tb_str.strip().split('\\n'):
                if line:
                    _log_ref('[CRASH] ' + line)
            sys.__excepthook__(exc_type, exc_value, exc_tb)
        sys.excepthook = _hook

    # ── 数据源检测引擎 ──
    def _init_detector(self):
        self.detector = DetectionEngine()
        self.detector.register("mootdx", "mootdx", lambda: check_mootdx())
        self.detector.register("pytdx", "pytdx", lambda: check_pytdx())
        self.detector.register("eltdx", "eltdx", lambda: check_eltdx())
        self.detector.status_changed.connect(self._on_source_status_changed)
        self._src_detect_last_ts = 0.0        # 上次发起检测的 monotonic 时刻
        self._src_detect_running = False      # 检测进行中（避免并发两轮）
        self._src_last_states = {}            # {name: connected|failed}，用于「变化才记日志」
        self.sig_resume_detect.connect(lambda: self._request_source_detect("resume"))
        self.sig_detect_finished.connect(self._finish_source_detect)
        self._detect_timer = QTimer(self)
        self._detect_timer.timeout.connect(self._on_auto_detect)
        try:
            self._detect_timer.start(int(get_setting(self._settings, "refresh/detect_minutes")) * 60000)
        except Exception:
            self._detect_timer.start(3600000)
        # 启动后自动检测一次：不用手点，灯也会亮（与启动自检等重活错开 2.5s）
        if not ("pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST")):
            QTimer.singleShot(2500, lambda: self._request_source_detect("startup"))

    def _on_detect_check(self):
        """手动检测按钮：不受自动检测最小间隔限制。"""
        self._request_source_detect("manual", force=True)

    def _request_source_detect(self, reason: str = "auto", force: bool = False) -> bool:
        """统一检测入口（启动/唤醒/定时/手动）：带并发与最小间隔防抖。

        唤醒瞬间「定时器补触发」可能与「唤醒检测」撞车，用最小间隔合并；
        force=True（手动点「检测」）不受间隔限制。返回是否真的发起。
        """
        if getattr(self, "_src_detect_running", False):
            return False
        now = time.monotonic()
        last = getattr(self, "_src_detect_last_ts", 0.0)
        if not force and last and (now - last) < self._SRC_DETECT_MIN_GAP_S:
            return False
        self._src_detect_last_ts = now
        self._src_detect_running = True
        btn = getattr(self, "_src_detect_btn", None)
        if btn is not None:
            btn.setEnabled(False)
            btn.setText("检测中...")
        label = {"startup": "启动", "resume": "休眠恢复", "timer": "定时"}.get(reason)
        self._log("[检测] 正在检测数据源连接..."
                  if not label else f"[检测] 正在检测数据源连接（{label}触发）...")
        import threading

        def _run():
            try:
                self.detector.check_all_with_retry()
            except Exception as e:
                self.sig_log.emit(f"[检测] 检测异常: {e}")
            finally:
                # 正常路径由 status_changed 复位；这里兜底，检测函数抛异常也不卡死
                self.sig_detect_finished.emit()

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _on_auto_detect(self):
        """定时自动检测：全时段都测，非交易时段降频；睡醒由唤醒信号补一次。

        睡眠期间进程被挂起、QTimer 不会 fire，天然不检测。
        """
        interval = (self._SRC_DETECT_TRADE_INTERVAL_S if 8 <= datetime.now().hour <= 18
                    else self._SRC_DETECT_OFF_INTERVAL_S)
        last = getattr(self, "_src_detect_last_ts", 0.0)
        if last and (time.monotonic() - last) < interval:
            return
        self._request_source_detect("timer")

    def _finish_source_detect(self):
        """检测结束（含异常）：复位运行标记与按钮，避免永久卡在「检测中」。"""
        self._src_detect_running = False
        try:
            self._src_detect_done_at = datetime.now()   # 设置页徽章显示「最近检测 HH:MM」
        except Exception:
            pass
        btn = getattr(self, "_src_detect_btn", None)
        if btn is not None:
            btn.setEnabled(True)
            btn.setText("检测")

    def _on_source_status_changed(self, results):
        """灯与日志：灯实时刷新；日志只在状态发生变化时写（含首次）。"""
        states = getattr(self, "_src_last_states", None)
        if states is None:
            states = {}
            self._src_last_states = states
        for name, st in results.items():
            lbl = self._src_indicators.get(name)
            if lbl is None:
                continue
            if st.state == "connected":
                color = "#2ea043"
                tip = f"{name}: 已连接 ({st.latency_ms}ms)"
            elif st.state == "failed":
                color = "#f85149"
                # 失败原因必须透出：没装/没连上/没登录，处理方式完全不同
                err = str(getattr(st, "error", "") or "").strip()
                tip = f"{name}: 失败" + (f"\n{err}" if err else "")
            else:
                color = "#8b949e"
                tip = f"{name}: 未检测"
            lbl.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: bold;")
            lbl.setToolTip(tip)
        self._finish_source_detect()
        # 只在状态变化时写日志（首次 unknown→已连接/失败也算），避免定时检测刷屏
        for name, st in results.items():
            cur = st.state if st.state in self._SRC_STATE_TEXT else "unknown"
            prev = states.get(name)
            if prev == cur:
                continue
            states[name] = cur
            cur_txt = self._SRC_STATE_TEXT[cur]
            err_txt = str(getattr(st, "error", "") or "").strip() if cur == "failed" else ""
            if prev is None:
                extra = f" ({st.latency_ms}ms)" if cur == "connected" else ""
                self._log(f"[检测] {name}: {cur_txt}{extra}"
                          + (f" — {err_txt}" if err_txt else ""))
            else:
                tail = "（断连）" if cur == "failed" else ""
                self._log(f"[检测] {name}: {self._SRC_STATE_TEXT[prev]} → {cur_txt}{tail}"
                          + (f" — {err_txt}" if err_txt else ""))

    def _on_mk_filter(self, btn, mk_id):
        self._apply_mk_filter(mk_id)
        # 确保只有当前按钮 checked
        for b_id, b in self._mk_btns.items():
            b.setChecked(b_id == mk_id)

    def _on_tag_filter(self, btn, tag_key):
        self._apply_tag_filter(tag_key)
        for t_id, b in self._tag_btns.items():
            b.setChecked(t_id == tag_key)

    def _calc_fwd_return(self, s):
        """兼容旧调用：Signal 对象 -> 复用通用三日收益计算。"""
        if s is None:
            return None
        found, value = self._get_cached_fwd(getattr(s, "code", ""),
                                            getattr(s, "date", ""))
        return value if found else None

    def _calc_fwd_return_for(self, code: str, date_str: str):
        """兼容旧调用：仅返回已缓存的三日收益，未缓存返回 None。"""
        found, value = self._get_cached_fwd(code, date_str)
        return value if found else None

    def _fwd_cache_key(self, code, date_str):
        aj = get_setting(self._settings, "adj_mode")
        return (str(code), str(date_str), str(aj))

    def _get_cached_fwd(self, code, date_str):
        """返回 (是否已缓存, 值)。无代码/日期视为已缓存 None，避免发起空计算。"""
        if not code or not date_str:
            return True, None
        cache = getattr(self, "_fwd_return_cache", {})
        key = self._fwd_cache_key(code, date_str)
        if key in cache:
            return True, cache[key]
        return False, None

    def _paint_fwd_item(self, item, value):
        if value is None:
            return
        if value > 0:
            item.setForeground(Qt.red)
        elif value < 0:
            item.setForeground(Qt.darkGreen)
        else:
            item.setForeground(self._zero_pct_foreground())

    def _make_fwd_item(self, value, numeric=False):
        if numeric:
            fwd_val = value if value is not None else -999
            item = NumericItem(f"{value:+.2f}%" if value is not None else "--", fwd_val)
        else:
            item = QTableWidgetItem(f"{value:+.2f}%" if value is not None else "--")
        item.setTextAlignment(Qt.AlignCenter)
        self._paint_fwd_item(item, value)
        return item

    def _update_fwd_item(self, item, value, numeric=False):
        item.setText(f"{value:+.2f}%" if value is not None else "--")
        item.setTextAlignment(Qt.AlignCenter)
        if numeric and hasattr(item, "_value"):
            item._value = value if value is not None else -999
        self._paint_fwd_item(item, value)

    def _request_fwd_async(self, missing, context):
        """缺失项交给后台 Worker；同一时间只跑一个，新请求排队。"""
        if not missing:
            return
        self._fwd_request_id += 1
        request_id = self._fwd_request_id
        worker = getattr(self, "_fwd_worker", None)
        if worker is not None and worker.isRunning():
            self._fwd_pending = (request_id, missing, context)
            return
        self._start_fwd_worker(request_id, missing, context)

    def _start_fwd_worker(self, request_id, missing, context):
        from ui.fwd_return_worker import FwdReturnWorker
        worker = FwdReturnWorker(self.provider, request_id, missing,
                                 self._scanner_adj_mode(), self)
        worker.sig_result.connect(self._on_fwd_results)
        worker.finished.connect(self._on_fwd_worker_finished)
        self._fwd_worker = worker
        self._fwd_context = context
        worker.start()

    def _on_fwd_results(self, request_id, results):
        if request_id != self._fwd_request_id:
            return
        context = getattr(self, "_fwd_context", None) or {}
        numeric = bool(context.get("numeric"))
        items = context.get("items") or {}
        cache = getattr(self, "_fwd_return_cache", {})
        for code, date_str, value in results:
            cache[self._fwd_cache_key(code, date_str)] = value
            item = items.get((code, date_str))
            if item is not None:
                self._update_fwd_item(item, value, numeric)
        self._fwd_context = None

    def _on_fwd_worker_finished(self):
        worker = self.sender()
        if worker is self._fwd_worker:
            worker.deleteLater()
            self._fwd_worker = None
        pending = self._fwd_pending
        self._fwd_pending = None
        if pending is not None:
            request_id, missing, context = pending
            if request_id == self._fwd_request_id:
                self._start_fwd_worker(request_id, missing, context)

    def _on_copy_results(self):
        """复制当前筛选结果到剪贴板。"""
        rows = []
        for r in range(self._scan_table.rowCount()):
            cols = []
            for c in range(self._scan_table.columnCount()):
                item = self._scan_table.item(r, c)
                cols.append(item.text() if item else "")
            rows.append("\t".join(cols))
        if rows:
            QApplication.clipboard().setText("\n".join(rows))
            self._status.showMessage(f"已复制 {len(rows)} 行")

    def _on_turnover_ranking(self, checked=None):
        """成交排行按钮：在中栏显示/隐藏排行视图。"""
        if getattr(self, "_turnover_mode", False):
            self._exit_turnover_mode()
        else:
            self._enter_turnover_mode()

    def _enter_turnover_mode(self):
        """进入成交排行：中栏切到排行视图，空数据时自动刷新。"""
        if getattr(self, "_turnover_mode", False):
            return
        prev_right = self._main_splitter_right_width()
        prev_center = self._main_splitter_center_width()
        self._close_bottom_panel()
        self._exit_analysis_mode()
        # 板块筛选(全/主/创/科)只属于扫描表；排行模式下隐藏以降低中栏最小宽度
        self._set_mk_filter_buttons_visible(False)
        self._scan_table.setVisible(False)
        self._tag_row_widget.setVisible(False)
        self._analysis_view.setVisible(False)
        self._turnover_view.set_watch_codes(set(self._watchlist))
        self._turnover_view.setVisible(True)
        self._turnover_mode = True
        self._btn_turnover.setChecked(True)
        QTimer.singleShot(0, lambda: self._pin_kline_width_after_toggle(prev_right, prev_center))
        if self._turnover_view.is_empty():
            self._turnover_view.refresh()

    def _exit_turnover_mode(self):
        """退出成交排行：恢复扫描表格/标签行。"""
        if not getattr(self, "_turnover_mode", False):
            return
        prev_right = self._main_splitter_right_width()
        prev_center = self._main_splitter_center_width()
        self._turnover_mode = False
        self._turnover_view.setVisible(False)
        self._btn_turnover.setChecked(False)
        if not getattr(self, "_analysis_mode", False):
            self._scan_table.setVisible(True)
            self._tag_row_widget.setVisible(True)
        self._set_mk_filter_buttons_visible(True)
        QTimer.singleShot(0, lambda: self._pin_kline_width_after_toggle(prev_right, prev_center))

    def _set_mk_filter_buttons_visible(self, visible):
        """显隐顶部板块筛选按钮(全/主/创/科)；隐藏后中栏最小宽度显著变小。"""
        for btn in getattr(self, "_mk_btns", {}).values():
            btn.setVisible(visible)

    def _load_watchlist(self):
        import os, json
        wl_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "market_data", "watchlist.json")
        try:
            if os.path.exists(wl_path):
                with open(wl_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._watchlist = _normalize_watchlist_payload(data)
        except Exception:
            self._watchlist = {}

    def _save_watchlist(self):
        import os, json
        wl_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "market_data", "watchlist.json")
        try:
            os.makedirs(os.path.dirname(wl_path), exist_ok=True)
            with open(wl_path, "w", encoding="utf-8") as f:
                json.dump(self._watchlist, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _toggle_watch_stock(self, code, name):
        """加入/删除自选（扫描表右键/成交排行右键/搜索结果共用）并持久化。"""
        if code in self._watchlist:
            self._watchlist.pop(code, None)
            self._log(f"[自选] 已删除: {name} {code}")
        else:
            self._watchlist[code] = datetime.now().strftime("%Y%m%d")
            self._log(f"[自选] 已加入: {name} {code}")
        self._save_watchlist()
        if getattr(self, "_bottom_mode", None) == "watchlist":
            self._populate_wl_table()
        tv = getattr(self, "_turnover_view", None)
        if tv is not None:
            tv.set_watch_codes(set(self._watchlist))

    def _on_table_context_menu(self, pos):
        """右键菜单（扫描/分析/自选·预筛选三表统一）：
        加入自选/删除自选 + 加入正确/加入错误；已标注时附取消标注。"""
        tbl = self.sender()
        if tbl is None:
            return
        row = tbl.rowAt(pos.y())
        if row < 0:
            return
        code_col, name_col = self._table_code_name_cols(tbl)
        if code_col is None:
            return
        code_item = tbl.item(row, code_col)
        name_item = tbl.item(row, name_col) if name_col is not None else None
        if code_item is None:
            return
        code = code_item.text()
        name = name_item.text() if name_item is not None else code
        strategy_name, _ = self._row_strategy_context(tbl, row, code_col)
        menu = QMenu(self)
        act_wl = menu.addAction(("删除自选" if code in self._watchlist else "加入自选") + f" [{name}]")
        act_correct = menu.addAction(f"加入正确 [{name}]")
        act_wrong = menu.addAction(f"加入错误 [{name}]")
        if not strategy_name:
            act_correct.setEnabled(False)
            act_wrong.setEnabled(False)
            tip = "自选池无策略/日期，请在扫描或分析中标注"
            act_correct.setToolTip(tip)
            act_wrong.setToolTip(tip)
        act_remove = None
        cur_label = self._get_annotation_label(code, strategy_name) if strategy_name else None
        if cur_label:
            act_remove = menu.addAction(f"取消标注 [{name}]（当前:{cur_label}）")
        chosen = menu.exec_(tbl.mapToGlobal(pos))
        if chosen == act_wl:
            self._toggle_watch_stock(code, name)
        elif chosen == act_correct or chosen == act_wrong:
            label = "正确" if chosen == act_correct else "错误"
            self._annotate_selected(label, anchor_row=row, table=tbl,
                                    strategy_name=strategy_name, code_col=code_col)
        elif chosen == act_remove:
            self._remove_annotation(code, strategy_name)

    def _table_code_name_cols(self, tbl):
        """按表返回(代码列, 名称列)；扫描表代码在 col1，其余表在 col0。"""
        if tbl is self._scan_table:
            return 1, 2
        if tbl is self._wl_table or tbl is self._analysis_table:
            return 0, 1
        return None, None

    def _row_strategy_context(self, tbl, row, code_col):
        """解析该行所属的策略与日期（用于标注）。返回 (strategy_name, date_str)。"""
        if tbl is self._scan_table:
            sname = getattr(self._current_strategy, "name", "") if self._current_strategy else ""
            return sname, ""
        if tbl is self._analysis_table:
            item = tbl.item(row, code_col)
            rec = item.data(Qt.UserRole) if item is not None else None
            if isinstance(rec, dict):
                return rec.get("strategy", ""), rec.get("date", "")
            return self._analysis_panel_strategy(), ""
        if tbl is self._wl_table:
            if getattr(self, "_bottom_mode", None) == "prescreen":
                item = tbl.item(row, code_col)
                sig = item.data(Qt.UserRole) if item is not None else None
                if sig is not None:
                    sname = sig.meta.get("strategy", "") if isinstance(sig.meta, dict) else ""
                    return sname or "", sig.date or ""
            return "", ""
        return "", ""

    def _annotate_selected(self, label, anchor_row=None, table=None,
                           strategy_name=None, code_col=None):
        """把选中行股票标注为正确/错误（对应策略），标注后尝试重建画像。"""
        if table is None:
            table = self._scan_table
        if code_col is None:
            code_col, _ = self._table_code_name_cols(table)
        if code_col is None:
            return
        selected = set(index.row() for index in table.selectionModel().selectedRows())
        if anchor_row is not None:
            rows = selected if anchor_row in selected else {anchor_row}
        elif selected:
            rows = selected
        elif table.currentRow() >= 0:
            rows = {table.currentRow()}
        else:
            rows = set()
        if strategy_name is None:
            strategy_name = getattr(self._current_strategy, "name", "") if self._current_strategy else ""
        if not strategy_name:
            self._log("[标注] 未选择策略")
            return
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(str(STRATEGY_DIR))
        n = 0
        for r in rows:
            item = table.item(r, code_col)
            if item is None:
                continue
            sig = item.data(Qt.UserRole)
            if sig is None:
                continue
            if isinstance(sig, dict):
                signal = {
                    "name": sig.get("name", sig.get("code", "")),
                    "tag": sig.get("tag", ""),
                    "features": None,
                }
                mgr.add_annotation(strategy_name, sig.get("date", ""),
                                   sig.get("code", ""), label, signal=signal)
            else:
                signal = {
                    "name": sig.name,
                    "tag": sig.tag,
                    "features": sig.meta.get("features") if isinstance(sig.meta, dict) else None,
                }
                mgr.add_annotation(strategy_name, sig.date, sig.code, label, signal=signal)
            n += 1
        try:
            mgr.build_profile(strategy_name)
        except Exception:
            pass
        self._log(f"[标注] 已加入{label}: {n} 条（策略: {strategy_name}）")

    def _get_annotation_label(self, code, strategy_name=None):
        """指定策略下该 code 的最近标注（正确/错误/None）。"""
        if strategy_name is None:
            strategy_name = getattr(self._current_strategy, "name", "") if self._current_strategy else ""
        if not strategy_name:
            return None
        from engine.strategy_manager import StrategyManager
        try:
            mgr = StrategyManager(str(STRATEGY_DIR))
            label = None
            for a in mgr.get_annotations(strategy_name):
                if a["code"] == code:
                    label = a["label"]
            return label
        except Exception:
            return None

    def _remove_annotation(self, code, strategy_name=None):
        """取消指定策略下该 code 的全部标注，并重建画像。"""
        if strategy_name is None:
            strategy_name = getattr(self._current_strategy, "name", "") if self._current_strategy else ""
        if not strategy_name:
            self._log("[标注] 未选择策略")
            return
        from engine.strategy_manager import StrategyManager
        mgr = StrategyManager(str(STRATEGY_DIR))
        n = mgr.remove_annotation(strategy_name, code)
        try:
            mgr.build_profile(strategy_name)
        except Exception:
            pass
        self._log(f"[标注] 已取消 {code} 标注（移除 {n} 条）")


    def _calc_signal_date(self, df, focus_date, tag):
        """由买入日(focus_date)回退 tag 的 N 个交易日，得到信号日真实日期(YYYYMMDD)。"""
        if df is None or not focus_date or not tag or "date" not in df.columns:
            return ""
        m = re.match(r'(\d+)', tag)
        if not m:
            return ""
        dist = int(m.group(1))
        norm = [str(d).replace('-', '')[:8] for d in df["date"].tolist()]
        if focus_date not in norm:
            return ""
        fi = norm.index(focus_date)
        if fi - dist < 0:
            return ""
        return norm[fi - dist]

    def _init_analysis_panel(self):
        """分析面板：刷新策略下拉（保留当前选择）与归档日期/日历标记。"""
        names = list(self._strategies.keys())
        cur = getattr(self, "_analysis_strat_combo", None)
        sel = cur.currentText() if cur is not None else ""
        if sel not in names:
            sel = getattr(self._current_strategy, "name", "") if self._current_strategy else ""
        if sel not in names:
            sel = names[0] if names else ""
        if cur is not None:
            cur.blockSignals(True)
            cur.clear()
            cur.addItems(names)
            if sel:
                cur.setCurrentText(sel)
            cur.blockSignals(False)
        self._sync_analysis_month_picker_width()
        self._refresh_analysis_dates()

    # ── 分析页：按月归档状态 / 视图切换 ────────────────────────────────
    def _analysis_month_archive_stats(self, year=None, month=None):
        """所选年月的分析归档统计：交易日数 / 已归档天数 / 命中条数 / 最后归档日。"""
        import calendar as _cal
        from domain.calendar import is_trade_day
        try:
            year = int(year if year is not None else self._analysis_year_spin.value())
            month = int(month if month is not None else self._analysis_month_combo.currentIndex() + 1)
        except Exception:
            return {"year": 0, "month": 0, "total_days": 0, "archived": 0,
                    "hits": 0, "last": ""}
        today = datetime.now().date()
        try:
            ndays = _cal.monthrange(year, month)[1]
        except Exception:
            ndays = 0
        total = 0
        for day in range(1, ndays + 1):
            try:
                d = datetime(year, month, day)
            except ValueError:
                continue
            if d.date() > today or not is_trade_day(d):
                continue
            total += 1
        out = {"year": year, "month": month, "total_days": total,
               "archived": 0, "hits": 0, "last": ""}
        try:
            sname = self._analysis_panel_strategy() if hasattr(self, "_analysis_strat_combo") else ""
        except Exception:
            sname = ""
        if not sname:
            return out
        try:
            from engine.history_archive import (list_dates_with_analysis_records,
                                                analysis_records_count)
            prefix = "%04d%02d" % (year, month)
            dates = [str(d) for d in list_dates_with_analysis_records(self._analysis_base_dir, sname)
                     if str(d).startswith(prefix)]
            hits = 0
            for ds in dates:
                n = analysis_records_count(self._analysis_base_dir, sname, ds)
                hits += int(n or 0)
            out.update(archived=len(dates), hits=hits, last=(max(dates) if dates else ""))
        except Exception:
            pass
        return out

    def _analysis_month_status_text(self, st=None):
        st = st if st is not None else self._analysis_month_archive_stats()
        total = int(st.get("total_days") or 0)
        archived = int(st.get("archived") or 0)
        hits = int(st.get("hits") or 0)
        month = int(st.get("month") or (self._analysis_month_combo.currentIndex() + 1))
        if total <= 0:
            return "本月没有可扫描的交易日"
        text = f"{month}月已归档 {archived}/{total} 天，命中 {hits} 条"
        if archived < total:
            text += f"（还差 {total - archived} 天）"
        return text

    def _refresh_analysis_month_stats(self):
        # 日视图不需要月统计：直接返回，不读文件
        if not getattr(self, "_analysis_month_view", False):
            return None
        st = self._analysis_month_archive_stats()
        self._set_analysis_status(self._analysis_month_status_text(st))
        return st

    def _on_analysis_month_changed(self, *_args):
        # 只有正在看月汇总时才更新那行月状态；日视图不动
        if getattr(self, "_analysis_month_view", False):
            self._refresh_analysis_month_stats()

    def _shift_analysis_month(self, delta):
        """上一月 / 下一月：改年月 → 自动加载该月汇总（缺天会自动补扫）。"""
        y = int(self._analysis_year_spin.value())
        m = self._analysis_month_combo.currentIndex() + 1
        total = y * 12 + (m - 1) + int(delta)
        ny, nm0 = divmod(total, 12)
        self._analysis_year_spin.setValue(ny)
        self._analysis_month_combo.setCurrentIndex(nm0)
        self._on_analysis_month_summary()

    def _on_analysis_prev_month(self):
        self._shift_analysis_month(-1)

    def _on_analysis_next_month(self):
        self._shift_analysis_month(1)

    def _sync_analysis_month_picker_width(self):
        """上面「年+月」两个下拉的总宽 = 策略下拉框宽度。"""
        pick = getattr(self, "_analysis_month_picker", None)
        cb = getattr(self, "_analysis_strat_combo", None)
        if pick is None or cb is None:
            return
        try:
            w = max(150, cb.sizeHint().width())
            cb.setFixedWidth(w)
            pick.setFixedWidth(w)
        except Exception:
            pass

    # ── 年度扫描（跨两行按钮；点开选年份 → 年度补缺）──────────────────
    def _fill_analysis_year_menu(self):
        menu = getattr(self, "_analysis_year_menu", None)
        if menu is None:
            return
        menu.clear()
        cur = datetime.now().year
        for y in range(cur, 2014, -1):
            act = menu.addAction(f"{y}年")
            act.setData(int(y))

    def _on_analysis_year_menu_triggered(self, action):
        try:
            year = int(action.data())
        except Exception:
            return
        self._on_analysis_year_scan(year)

    def _analysis_year_archive_stats(self, year=None):
        """所选年份的分析归档统计：年内交易日数 / 已归档天数 / 命中条数。"""
        from domain.calendar import is_trade_day
        try:
            year = int(year if year is not None else self._analysis_year_spin.value())
        except Exception:
            return {"year": 0, "total_days": 0, "archived": 0, "hits": 0, "last": ""}
        today = datetime.now().date()
        total = 0
        d = datetime(year, 1, 1)
        while d.year == year:
            if d.date() <= today and is_trade_day(d):
                total += 1
            d += timedelta(days=1)
        out = {"year": year, "total_days": total, "archived": 0, "hits": 0, "last": ""}
        try:
            sname = self._analysis_panel_strategy() if hasattr(self, "_analysis_strat_combo") else ""
        except Exception:
            sname = ""
        if not sname:
            return out
        try:
            from engine.history_archive import (list_dates_with_analysis_records,
                                                analysis_records_count)
            prefix = "%04d" % year
            dates = [str(d) for d in list_dates_with_analysis_records(self._analysis_base_dir, sname)
                     if str(d).startswith(prefix)]
            hits = 0
            for ds in dates:
                hits += int(analysis_records_count(self._analysis_base_dir, sname, ds) or 0)
            out.update(archived=len(dates), hits=hits, last=(max(dates) if dates else ""))
        except Exception:
            pass
        return out

    def _analysis_year_status_text(self, st=None):
        st = st if st is not None else self._analysis_year_archive_stats()
        year = int(st.get("year") or self._analysis_year_spin.value())
        total = int(st.get("total_days") or 0)
        archived = int(st.get("archived") or 0)
        hits = int(st.get("hits") or 0)
        if total <= 0:
            return f"{year}年没有可扫描的交易日"
        return f"{year}年已归档 {archived}/{total} 天，命中 {hits} 条"

    def _on_analysis_year_scan(self, year):
        """年度补缺：缺哪月补哪月；完成后只把状态行提示为年度归档统计。"""
        sname = self._analysis_panel_strategy()
        strategy = self._strategies.get(sname) if sname else None
        if not strategy:
            self._log("[分析] 年度扫描：没有选中策略")
            return
        th = getattr(self, "_analysis_year_thread", None)
        mth = getattr(self, "_analysis_month_thread", None)
        if (th is not None and th.isRunning()) or (mth is not None and mth.isRunning()):
            self._log("[分析] 已有本月/年度扫描在运行，本次年度扫描忽略")
            return
        st = self._analysis_year_archive_stats(year)
        total = int(st.get("total_days") or 0)
        if total <= 0:
            self._set_analysis_status(self._analysis_year_status_text(st))
            return
        archived = int(st.get("archived") or 0)
        if archived >= total:
            self._set_analysis_status(self._analysis_year_status_text(st))
            self._log(f"[分析] {year}年已归档 {archived}/{total} 天，无需补扫")
            return
        strategy = self._reload_analysis_strategy(sname) or strategy
        strategy_hash = self._analysis_strategy_hash(strategy)
        self._analysis_year_scan_year = int(year)
        self._analysis_year_cancel_event = threading.Event()
        self._analysis_month_sum_btn.setEnabled(False)
        self._analysis_month_force_btn.setEnabled(False)
        self._analysis_year_scan_btn.setEnabled(False)
        self._analysis_month_cancel_btn.setVisible(True)
        self._analysis_month_cancel_btn.setEnabled(True)
        self._analysis_month_progress.setText("年度补缺扫描准备中...")
        self._analysis_month_bar.setVisible(True)
        self._analysis_month_bar.setRange(0, 0)
        self._analysis_month_bar.setValue(0)
        self._log(f"[分析] 年度补缺扫描 {year} 年：缺 {total - archived} 天，"
                  "按当前策略补扫（已有归档跳过）...")
        self._analysis_year_thread = _AnalysisYearThread(
            self.scheduler, strategy, year, self._analysis_year_cancel_event,
            strategy_hash=strategy_hash)
        if self._track_task("分析年度", kind="analysis", weight=2,
                            thread=self._analysis_year_thread) is None:
            self._analysis_month_sum_btn.setEnabled(True)
            self._analysis_month_force_btn.setEnabled(True)
            self._analysis_year_scan_btn.setEnabled(True)
            self._analysis_month_cancel_btn.setVisible(False)
            self._analysis_month_progress.setText("")
            self._analysis_month_bar.setVisible(False)
            self._log("[分析] 已有重任务在运行，本次年度扫描取消，请稍后再试")
            return
        self._analysis_year_thread.sig_log.connect(self._log)
        self._analysis_year_thread.sig_progress.connect(self._on_analysis_month_progress)
        self._analysis_year_thread.sig_done.connect(self._on_analysis_year_done)
        self._analysis_year_thread.start()

    def _on_analysis_year_done(self, stats):
        self._analysis_month_sum_btn.setEnabled(True)
        self._analysis_month_force_btn.setEnabled(True)
        self._analysis_year_scan_btn.setEnabled(True)
        self._analysis_month_cancel_btn.setVisible(False)
        self._analysis_month_cancel_btn.setEnabled(True)
        self._analysis_month_bar.setVisible(False)
        lbl = getattr(self, "_analysis_month_progress", None)
        if lbl is not None:
            lbl.setText("年度补缺完成: 扫描 {} 天 / 入选 {} 只".format(
                stats.get("scanned", 0), stats.get("total", 0)))
        self._log("[分析] 年度扫描完成: 扫描 {} 天 / 入选 {} 只 / 跳过已归档 {} / "
                  "数据不足 {}".format(stats.get("scanned", 0), stats.get("total", 0),
                                     stats.get("skipped", 0), stats.get("nodata", 0)))
        try:
            ys = self._analysis_year_archive_stats(
                getattr(self, "_analysis_year_scan_year", None))
            self._set_analysis_status(self._analysis_year_status_text(ys))
        except Exception:
            pass

    def _on_analysis_month_summary(self):
        """本月汇总（按钮）：缺的交易日先自动补扫（补缺）→ 补完再显示汇总。"""
        sname = self._analysis_panel_strategy()
        if not sname:
            return
        th = getattr(self, "_analysis_month_thread", None)
        if th is not None and th.isRunning():
            self._log("[分析] 本月扫描正在运行，结束后会自动显示本月汇总")
            self._analysis_month_after_scan = "summary"
            return
        st = self._analysis_month_archive_stats()
        total = int(st.get("total_days") or 0)
        archived = int(st.get("archived") or 0)
        if total > 0 and archived < total:
            miss = total - archived
            self._log(f"[分析] {st.get('month', '')}月缺 {miss} 个交易日归档，"
                      "自动补扫（补缺）后再汇总…")
            self._analysis_month_after_scan = "summary"
            self._start_analysis_month_scan(force=False)
            return
        self._show_analysis_month_summary()

    def _show_analysis_month_summary(self):
        """本月汇总：合并当月全部归档命中记录，一次命中一行；点击进K线按行内日期标 U/P。"""
        sname = self._analysis_panel_strategy()
        if not sname:
            return
        from engine.history_archive import list_dates_with_records, load_day
        year = self._analysis_year_spin.value()
        month = self._analysis_month_combo.currentIndex() + 1
        prefix = f"{year}{month:02d}"
        dates = [d for d in list_dates_with_records(self._analysis_base_dir, sname)
                 if d.startswith(prefix)]
        records = []
        for ds in dates:
            for rec in load_day(self._analysis_base_dir, sname, ds):
                if not isinstance(rec, dict) or rec.get("empty") or not rec.get("code"):
                    continue
                rec.setdefault("strategy", sname)
                records.append(rec)
        records.sort(key=lambda r: (r.get("date", ""), r.get("code", "")), reverse=True)
        self._analysis_month_view = True
        self._analysis_table.setHorizontalHeaderLabels(["代码", "名称", "板块", "策略", "日期", "三日收益", "评分"])
        self._analysis_table.setSortingEnabled(False)     # 逐行填充期间不打乱顺序
        self._analysis_table.setRowCount(len(records))
        # 名称列取的是归档快照：若归档写入时本机名称表为空，快照里存的就是代码本身
        # （engine/scanner.py:520），显示层用当前名称表兜底，避免为此重写历史归档。
        # 名称表整个循环只取一次（与 _refresh_watchlist 同法），避免逐行查表。
        name_map = self._current_name_map()
        boards = self._board_lookup()
        fwd_missing = []
        fwd_items = {}
        for r, rec in enumerate(records):
            _it = QTableWidgetItem(rec.get("code", "")); _it.setData(Qt.UserRole, rec); _it.setTextAlignment(Qt.AlignCenter)
            self._analysis_table.setItem(r, 0, _it)
            disp_name = self._resolve_display_name(rec.get("code", ""), rec.get("name"), name_map)
            if disp_name != rec.get("name"):
                rec["name"] = disp_name  # 仅内存回填：点股进 K 线、标注复用同一份 rec
            _it = QTableWidgetItem(disp_name); _it.setTextAlignment(Qt.AlignCenter)
            self._analysis_table.setItem(r, 1, _it)
            self._analysis_table.setItem(
                r, 2, self._centered_item(boards.get(rec.get("code", "") or "") or "—"))
            self._analysis_table.setItem(
                r, 3, self._centered_item(self._short_strategy(rec.get("strategy", ""))))
            self._analysis_table.setItem(
                r, 4, self._centered_item(self._short_date(rec.get("date", ""))))
            fwd_code = rec.get("code", "") or ""
            fwd_date = str(rec.get("date", "") or "")
            found, fwd_value = self._get_cached_fwd(fwd_code, fwd_date)
            fwd_item = self._make_fwd_item(fwd_value)
            if not found and fwd_date:
                fwd_missing.append((fwd_code, fwd_date))
                fwd_items[(fwd_code, fwd_date)] = fwd_item
            self._analysis_table.setItem(r, 5, fwd_item)
            score = rec.get("score")
            _it = QTableWidgetItem(self._format_score(score))
            _it.setTextAlignment(Qt.AlignCenter)
            self._analysis_table.setItem(r, 6, _it)
        self._refresh_analysis_month_stats()   # 只显示一行月状态
        self._status.showMessage(f"分析模式 — {year}-{month:02d} 月汇总共 {len(records)} 条命中")
        btn = getattr(self, "_analysis_scan_btn", None)
        if btn is not None:
            btn.setEnabled(True)
            btn.setText("扫描该日")
        self._request_fwd_async(fwd_missing, {"numeric": False, "items": fwd_items})
        self._finish_table_fill(self._analysis_table)
        self._prefetch_realtime_overlay([r.get("code", "") for r in records])

    def _set_analysis_date_text(self, date_str):
        """日期按钮文字：YY.MM.DD（如 26.07.08）；点它打开日历。"""
        btn = getattr(self, "_analysis_date_btn", None)
        s = str(date_str or "")
        if btn is not None and len(s) == 8 and s.isdigit():
            btn.setText(f"{s[2:4]}.{s[4:6]}.{s[6:8]}")

    def _on_prev_analysis_date(self):
        if self._analysis_date_idx > 0:
            self._analysis_date_idx -= 1
            self._on_analysis_date_clicked(self._analysis_dates[self._analysis_date_idx])

    def _on_next_analysis_date(self):
        if self._analysis_date_idx < len(self._analysis_dates) - 1:
            self._analysis_date_idx += 1
            self._on_analysis_date_clicked(self._analysis_dates[self._analysis_date_idx])

    def _on_analysis_date_clicked(self, date_str):
        self._analysis_month_view = False  # 任何日期导航退出月汇总视图
        self._set_analysis_date_text(date_str)
        strategy = self._analysis_panel_strategy()
        if not strategy:
            return
        from engine.history_archive import load_day
        records = load_day(self._analysis_base_dir, strategy, date_str)
        self._current_analysis_records = records
        self._analysis_table.setHorizontalHeaderLabels(["代码","名称","板块","策略","日期","三日收益","评分"])
        self._analysis_table.setSortingEnabled(False)
        self._analysis_table.setRowCount(len(records))
        # 与「本月汇总」同理：名称来自归档快照，快照里可能是代码（写入时名称表为空），
        # 显示层用当前名称表兜底；名称表整轮只取一次。
        name_map = self._current_name_map()
        boards = self._board_lookup()
        fwd_missing = []
        fwd_items = {}
        for r, rec in enumerate(records):
            if rec.get("empty"):
                _it = QTableWidgetItem("—"); _it.setData(Qt.UserRole, rec); _it.setTextAlignment(Qt.AlignCenter)
                self._analysis_table.setItem(r, 0, _it)
                _it = QTableWidgetItem(rec.get("reason", "空")); _it.setTextAlignment(Qt.AlignCenter)
                self._analysis_table.setItem(r, 1, _it)
                self._analysis_table.setItem(r, 2, self._centered_item("—"))
                self._analysis_table.setItem(
                    r, 3, self._centered_item(self._short_strategy(rec.get("strategy",""))))
                self._analysis_table.setItem(
                    r, 4, self._centered_item(self._short_date(rec.get("date",""))))
                self._analysis_table.setItem(r, 5, self._centered_item("—"))
                self._analysis_table.setItem(r, 6, self._centered_item("—"))
                continue
            _it = QTableWidgetItem(rec.get("code","")); _it.setData(Qt.UserRole, rec); _it.setTextAlignment(Qt.AlignCenter)
            self._analysis_table.setItem(r, 0, _it)
            disp_name = self._resolve_display_name(rec.get("code",""), rec.get("name"), name_map)
            if disp_name != rec.get("name"):
                rec["name"] = disp_name  # 仅内存回填：点股进 K 线、标注复用同一份 rec
            _it = QTableWidgetItem(disp_name); _it.setTextAlignment(Qt.AlignCenter)
            self._analysis_table.setItem(r, 1, _it)
            self._analysis_table.setItem(
                r, 2, self._centered_item(boards.get(rec.get("code","") or "") or "—"))
            self._analysis_table.setItem(
                r, 3, self._centered_item(self._short_strategy(rec.get("strategy",""))))
            self._analysis_table.setItem(
                r, 4, self._centered_item(self._short_date(rec.get("date",""))))
            fwd_code = rec.get("code", "") or ""
            fwd_date = str(rec.get("date", "") or "")
            found, fwd_value = self._get_cached_fwd(fwd_code, fwd_date)
            fwd_item = self._make_fwd_item(fwd_value)
            if not found and fwd_date:
                fwd_missing.append((fwd_code, fwd_date))
                fwd_items[(fwd_code, fwd_date)] = fwd_item
            self._analysis_table.setItem(r, 5, fwd_item)
            score = rec.get("score")
            _it = QTableWidgetItem(self._format_score(score))
            _it.setTextAlignment(Qt.AlignCenter)
            self._analysis_table.setItem(r, 6, _it)
        real = sum(1 for rec in records if rec.get("code"))
        empty = len(records) - real
        total_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]} 共 {real} 只"
        if empty:
            total_str += f"（含 {empty} 条无命中）"
        self._status.showMessage(f"分析模式 — {total_str}")
        self._analysis_current_date = date_str
        self._request_fwd_async(fwd_missing, {"numeric": False, "items": fwd_items})
        self._finish_table_fill(self._analysis_table)
        self._prefetch_realtime_overlay([r.get("code", "") for r in records])
        _dates = getattr(self, "_analysis_dates", [])
        if date_str in _dates:
            self._analysis_date_idx = _dates.index(date_str)
        cal = getattr(self, "_analysis_cal", None)
        if cal is not None:
            qd = QDate(int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8]))
            if cal.selectedDate() != qd:
                cal.setSelectedDate(qd)
        has_archive = date_str in _dates
        btn = getattr(self, "_analysis_scan_btn", None)
        if btn is not None:
            btn.setEnabled(True)
            btn.setText("重扫当日" if has_archive else "扫描该日")
        date_label = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
        if real:
            state = "已归档" if has_archive else "无归档"
            self._set_analysis_status(f"{date_label} · {state} · 共 {real} 只")
        elif has_archive:
            if empty:
                self._set_analysis_status(f"{date_label} · 候选池无命中")
            else:
                self._set_analysis_status(f"{date_label} · 无最终信号，可扫描该日")
        else:
            self._set_analysis_status(f"{date_label} · 无归档")

    def _on_stock_clicked(self, row, col):
        tbl = self.sender()
        self._open_row_stock(tbl, row)

    def _on_nav_activated(self, tbl, row):
        """中栏表格里按回车/→：打开当前行股票的 K 线（与点击同一套逻辑）。"""
        self._open_row_stock(tbl, row)

    def _on_nav_preview(self, tbl, row):
        """Ctrl+滚轮换选中：日志留痕（便于排查滚轮事件是否真的到达），并联动 K 线。"""
        try:
            code = tbl.item(row, 0).text() if tbl.item(row, 0) else ""
        except Exception:
            code = ""
        self._log(f"[中栏] Ctrl+滚轮 选中第 {row + 1} 行 {code}")
        self._open_row_stock(tbl, row)

    def _open_row_stock(self, tbl, row):
        sig = None
        if tbl is self._scan_table:
            code_item = tbl.item(row, 1)
            name_item = tbl.item(row, 2)
            if code_item is not None:
                sig = code_item.data(Qt.UserRole)
            if sig is None and 0 <= row < len(getattr(self, "_current_view_signals", [])):
                sig = self._current_view_signals[row]
        elif tbl is self._wl_table:
            code_item = tbl.item(row, 0)
            name_item = tbl.item(row, 1)
            if getattr(self, "_bottom_mode", None) == "prescreen" and code_item is not None:
                sig = code_item.data(Qt.UserRole)
        elif tbl is self._analysis_table:
            code_item = tbl.item(row, 0)
            name_item = tbl.item(row, 1)
            rec = code_item.data(Qt.UserRole) if code_item is not None else None
            if isinstance(rec, dict):
                if rec.get("empty"):
                    self._status.showMessage(
                        f"{rec.get('date','')} {rec.get('strategy','')} 无命中记录，无K线可看")
                    return
                sig = Signal(code=rec.get("code",""), name=rec.get("name",""),
                             date=rec.get("date",""), tag=rec.get("tag",""),
                             market=rec.get("market",""),
                             meta={"strategy": rec.get("strategy","")})
        else:
            code_item = name_item = None
        if not code_item or not name_item:
            return
        code = code_item.text()
        name = name_item.text()
        self._show_kline(code, name, sig=sig)

    def _on_fg(self, mode):
        if mode == "trend":
            self._on_fg_trend()
            return
        self._worker = FGWorker(self.fg_engine, mode)
        self._track_task("贪恐计算", kind="fg", weight=1, thread=self._worker)
        self._worker.sig_log.connect(self._log)
        self._worker.sig_result.connect(self._on_fg_result)
        self._worker.start()

    def _on_fg_trend(self):
        from ui.fg_trend_dialog import FGTrendDialog
        history = self.fg_engine.load_history()
        dlg = FGTrendDialog(history, engine=self.fg_engine, parent=self, log_cb=self._log)
        dlg.exec_()

    def _on_fg_calc(self):
        # 【特殊备注：可回滚·贪恐V2】注入了 V2 就先走 V2（盘中算当日实时值），
        # 没注入则原样走下面的 V1 逻辑。
        if getattr(self, "emotion_service", None) is not None:
            self._start_emotion_calc()
            return
        from datetime import datetime as _dt
        from domain.calendar import is_trade_day
        now = _dt.now()
        hm = now.hour * 100 + now.minute
        in_session = is_trade_day(now.date()) and (
            (930 <= hm <= 1130) or (1300 <= hm <= 1500)
        )
        self._on_fg("intraday" if in_session else "post_market")

    # ── 【特殊备注：可回滚·贪恐V2】中栏贪恐条改显示 V2（新增约 70 行）──────────
    # 回退：删掉 _start_emotion_calc/_on_emotion_result/_show_emotion_cached/
    #       _maybe_auto_refresh_emotion 四个方法与各自的调用点即可（V1 显示原样保留）。
    @staticmethod
    def _num_text(value):
        """分位值 → 一位小数文本；缺失显示「--」（不显示 0，避免把缺失当极值）。"""
        try:
            return "%.1f" % float(value)
        except (TypeError, ValueError):
            return "--"

    def _on_emotion_result(self, snap, tag=""):
        """贪恐 V2 快照 → 回填 V2 面板（中栏贪恐条已删除）。"""
        from engine.emotion.service import EmotionService
        fields = EmotionService.bar_fields(snap)
        value = fields.get("value")
        if value is None:
            return False
        # 【特殊备注：可回滚·贪恐V2】同一份快照回填 V2 面板：盘中算完立刻出现
        # 在 Score/指数/涨跌停三页末尾；收盘定稿快照则让面板回到序列里的当日行（见 set_intraday_snap）。
        panel = getattr(self, "_emotion_panel", None)
        if panel is not None:
            try:
                panel.set_intraday_snap(snap)
            except Exception as e:
                self._log(f"[贪恐V2] 面板盘中值回填失败: {e}")
        return True

    def _show_emotion_cached(self) -> bool:
        """用 V2 刷新贪恐条：命中返回 True；没有 V2 数据返回 False（调用方回退 V1）。

        盘中会顺带在后台算当日实时值（不阻塞界面），算完经 sig_result 回填。
        """
        service = getattr(self, "emotion_service", None)
        if service is None:
            return False
        try:
            view = service.display(wait_s=0.0)
        except Exception as e:
            self._log(f"[贪恐V2] 读取失败（回退 V1 显示）: {e}")
            return False
        snap = view.get("snapshot")
        if not snap:
            return False
        if not self._on_emotion_result(snap, tag=view.get("tag") or ""):
            return False
        if view.get("source") == "intraday":
            # 收盘后展示的是「当日最后一份盘中快照」（不再重算，重算只会得到
            # not_in_session）；只有盘中才值得在后台补算一次。
            from engine.emotion import intraday as _intraday
            if _intraday.in_session():
                self._maybe_start_emotion_intraday()
        return True

    def _maybe_start_emotion_intraday(self):
        """盘中后台补算当日实时值（一次性）：同一时刻只跑一个，失败只记日志。"""
        worker = getattr(self, "_emotion_worker", None)
        if worker is not None and worker.isRunning():
            return
        self._start_emotion_calc(mode="intraday", quiet=True)

    # ── 【特殊备注：可回滚·贪恐V2】V2 面板盘中自动刷新（新增约 70 行）─────────
    # 覆盖 Score / 指数 / 涨跌停 三页：盘中每 2 分钟把当日实时值叠到序列末尾重绘。
    # 回退：删掉 _init_emotion_intraday_timer/_emotion_intraday_tick/
    #       _emotion_panel_visible/_push_emotion_intraday_to_panel/_on_emotion_auto_done
    #       五个方法 + 下面的 _emotion_intraday_timer property，以及 __init__ 里的
    #       _init_emotion_intraday_timer() 调用、
    #       _show_emotion_v2 末尾那一行、_maybe_auto_refresh_emotion 的 sig_done 接线。
    def _init_emotion_intraday_timer(self):
        """常开定时器：到点自己判时段/可见性/并发（见 _emotion_intraday_tick）。

        定时器本身收口在 ui/intraday_timer.py；本页**不降频**（downshift_after=0）：
        盘中每轮是否有活可干由 _emotion_intraday_tick 自己判，失败也按同一节奏重试。
        """
        try:
            _emo_ms = int(get_setting(self._settings, "refresh/emotion_minutes")) * 60000
        except Exception:
            _emo_ms = self._EMOTION_INTRADAY_MS
        self._emotion_refresher = IntradayRefresher(
            self, _emo_ms, self._emotion_intraday_tick,
            downshift_after=0)
        self._emotion_refresher.start()

    @property
    def _emotion_intraday_timer(self):
        """盘中刷新定时器（常开）；实现见 ui/intraday_timer.py。"""
        return self._emotion_refresher.timer

    # ── 总览 Top5 概念：盘中快照自动刷新（每 2 分钟）────────────────────────
    _OVERVIEW_CONCEPT_MS = 120 * 1000

    def _init_overview_concept_timer(self):
        """总览 Top5 概念盘中自动刷新。

        Top5 读的是 data/concept/intraday.json（盘中快照）；没有它就退回 days/ 里
        最近一份定稿（上周五）。原来只有「概念」页的自动刷新会写这个文件，总览
        改版后概念页不再被打开 → 盘中永远不更新。这里改成常开定时器：
        盘中（含 15:00~15:05）每 2 分钟算一次 snapshot；15:05 后当天定稿一次。
        """
        self._ov_concept_worker = None
        self._ov_concept_finalized_day = ""
        self._ov_concept_members_workers = {}
        timer = QTimer(self)
        try:
            timer.setInterval(int(get_setting(self._settings, "refresh/concept_minutes")) * 60000)
        except Exception:
            timer.setInterval(self._OVERVIEW_CONCEPT_MS)
        timer.timeout.connect(self._overview_concept_tick)
        timer.start()
        self._overview_concept_timer = timer
        QTimer.singleShot(8000, self._overview_concept_tick)   # 启动后先跑一轮

    def _overview_concept_service(self):
        """复用总览图表引擎里的概念服务（设置里 Key 变了会自动重建客户端）。"""
        eng = getattr(self._overview_card, "_engine", None)
        page = getattr(eng, "_concept", None)
        if page is None:
            return None
        try:
            return page._ensure_service()
        except Exception as e:
            self._log(f"[概念] 服务不可用: {e}")
            return None

    def _start_overview_concept_worker(self) -> bool:
        """建并启动一次概念快照后台线程；返回是否真的启动了。"""
        worker = getattr(self, "_ov_concept_worker", None)
        if worker is not None and worker.isRunning():
            return False
        svc = self._overview_concept_service()
        if svc is None:
            return False
        try:
            from ui.concept_panel import _ConceptWorker
            worker = _ConceptWorker(svc, "snapshot", parent=self)
        except Exception as e:
            self._log(f"[概念] 后台取数线程创建失败: {e}")
            return False
        worker.sig_done.connect(self._on_overview_concept_done)
        worker.sig_error.connect(self._on_overview_concept_error)
        self._ov_concept_worker = worker
        worker.start()
        return True

    def _overview_closed_day_missing(self, now=None) -> str:
        """最近一个已收盘交易日的概念定稿还没落盘？返回那天(YYYYMMDD)，否则 ''。"""
        try:
            from engine.concept import store as cstore
            from engine.concept.service import latest_closed_day
            day = latest_closed_day(now or datetime.now())
            if not day:
                return ""
            return "" if day in set(cstore.day_dates()) else day
        except Exception:
            return ""

    def _start_overview_closed_day_worker(self) -> bool:
        """补「最近已收盘交易日」的概念定稿（官方指数快照，2 个请求约 1.5 秒）。"""
        worker = getattr(self, "_ov_concept_worker", None)
        if worker is not None and worker.isRunning():
            return False
        svc = self._overview_concept_service()
        if svc is None:
            return False
        worker = _OverviewClosedDayWorker(svc, parent=self)
        worker.sig_done.connect(self._on_overview_closed_day_done)
        worker.sig_error.connect(self._on_overview_concept_error)
        self._ov_concept_worker = worker
        worker.start()
        return True

    def _on_overview_closed_day_done(self, res):
        self._ov_concept_worker = None
        card = getattr(self, "_overview_card", None)
        if card is not None:
            card.set_concept_refreshing(False)
        res = res if isinstance(res, dict) else {}
        if res.get("error"):
            self._log(f"[概念] 刷新失败: {res.get('error')}")
            return
        if res.get("skipped"):
            self._log(f"[概念] {res.get('skipped')}")
            return
        day = str(res.get("day") or "")
        n = int(res.get("boards") or 0)
        if day:
            self._log(f"[概念] 已补 {day} 收盘定稿（{n} 个板块），Top5 已更新")
        try:
            self._refresh_overview_card()
        except Exception:
            pass

    def _overview_concept_tick(self):
        worker = getattr(self, "_ov_concept_worker", None)
        if worker is not None and worker.isRunning():
            return
        now = datetime.now()
        if overview_concept_due(now, self._ov_concept_finalized_day):
            self._start_overview_concept_worker()
            return
        # 盘前/午休/非交易日：最近已收盘交易日的定稿缺了 → 官方快照补上
        if self._overview_closed_day_missing(now):
            self._start_overview_closed_day_worker()

    def _on_overview_concept_refresh_clicked(self):
        """Top5 概念右边的「刷新」：立刻抓一次（不看定时器的时段门禁）。

        - 盘中（含 15:00~15:05）：走 _ConceptWorker('snapshot') → 当日快照/定稿；
        - 盘前 / 非交易日：最近已收盘交易日的定稿缺了 → 用官方指数快照补上（约 1.5 秒）；
          没有缺口就重读本地数据（日志说明「已是最新」）。
        """
        card = getattr(self, "_overview_card", None)
        worker = getattr(self, "_ov_concept_worker", None)
        if worker is not None and worker.isRunning():
            self._log("[概念] 正在刷新 Top5 概念，请稍候…")
            return
        if self._overview_concept_service() is None:
            self._log("[概念] 暂不可用：未配置同花顺 Key（设置 → 数据源 Key）")
            return
        now = datetime.now()
        if card is not None:
            card.set_concept_refreshing(True)
        if overview_concept_due(now, self._ov_concept_finalized_day):
            self._log("[概念] 手动刷新 Top5 概念…")
            ok = self._start_overview_concept_worker()
        else:
            missing = self._overview_closed_day_missing(now)
            if missing:
                self._log(f"[概念] 手动刷新 Top5 概念：补 {missing} 收盘定稿…")
                ok = self._start_overview_closed_day_worker()
            else:
                ok = False
                self._log("[概念] Top5 已是最新（最近已收盘交易日的数据已在本地）")
                try:
                    self._refresh_overview_card()
                except Exception:
                    pass
        if not ok and card is not None:
            card.set_concept_refreshing(False)

    def _on_overview_concept_error(self, msg):
        self._ov_concept_worker = None
        card = getattr(self, "_overview_card", None)
        if card is not None:
            card.set_concept_refreshing(False)
        self._log(f"[概念] 总览刷新失败: {msg}")

    def _on_overview_concept_done(self, res):
        self._ov_concept_worker = None
        card = getattr(self, "_overview_card", None)
        if card is not None:
            card.set_concept_refreshing(False)
        res = res if isinstance(res, dict) else {}
        if res.get("error"):
            self._log(f"[概念] 总览刷新失败: {res.get('error')}")
            return
        if res.get("skipped"):
            hint = res.get("hint") or res.get("skipped")
            self._log(f"[概念] {hint}")
            try:
                self._refresh_overview_card()
            except Exception:
                pass
            return
        if res.get("finalized"):
            self._ov_concept_finalized_day = datetime.now().strftime("%Y%m%d")
            self._log("[概念] 概念板块已定稿，总览 Top5 已更新")
        else:
            ts = res.get("ts") or ""
            n = len(res.get("rows") or [])
            if ts:
                self._log(f"[概念] 盘中快照已更新 {ts}（{n} 个板块）")
        try:
            self._refresh_overview_card()
        except Exception:
            pass

    # ── Top5 概念 → 点一行展开成分股 ─────────────────────────────────────────
    def _on_overview_concept_clicked(self, name):
        """Top5 概念点一行 → 后台取该板块成分股 + 每只涨跌幅，回填展开面板。"""
        name = str(name or "").strip()
        if not name:
            return
        workers = getattr(self, "_ov_concept_members_workers", None)
        if workers is None:
            workers = self._ov_concept_members_workers = {}
        w = workers.get(name)
        if w is not None and w.isRunning():
            return
        self._start_overview_concept_members_worker(name)

    def _start_overview_concept_members_worker(self, name):
        svc = self._overview_concept_service()
        if svc is None:
            self._log("[概念] 取成分股暂不可用：未配置同花顺 Key")
            return False
        try:
            name_map = self._current_name_map()
        except Exception:
            name_map = {}
        workers = getattr(self, "_ov_concept_members_workers", None)
        if workers is None:
            workers = self._ov_concept_members_workers = {}
        w = workers.get(name)
        if w is not None and w.isRunning():
            return False
        worker = _OverviewConceptMembersWorker(svc, name, name_map, parent=self)
        worker.sig_done.connect(self._on_overview_concept_members_done)
        worker.sig_error.connect(self._on_overview_concept_members_error)
        workers[name] = worker
        worker.start()
        return True

    def _on_overview_concept_members_done(self, res):
        res = res if isinstance(res, dict) else {}
        name = str(res.get("name") or "")
        workers = getattr(self, "_ov_concept_members_workers", None) or {}
        w = workers.pop(name, None)
        if w is not None:
            try:
                w.deleteLater()
            except Exception:
                pass
        card = getattr(self, "_overview_card", None)
        if card is not None and name:
            card.show_concept_members(res)      # 卡片自己判断是否仍是当前展开的概念
        if res.get("error"):
            self._log(f"[概念] 取「{name}」成分股失败: {res.get('error')}")

    def _on_overview_concept_members_error(self, msg):
        self._log(f"[概念] 取成分股异常: {msg}")

    def _on_concept_stock_clicked(self, code, name):
        """点 Top5 展开的成分股 → 最右侧看 K 线。"""
        code = str(code or "")
        if not code:
            return
        try:
            self._show_kline(code, str(name or code))
        except Exception as e:
            self._log(f"[概念] 打开 K 线失败: {e}")

    def _on_concept_stock_menu(self, code, name, pos):
        """右键 Top5 展开的成分股 → 加入/删除自选。"""
        code = str(code or "")
        if not code:
            return
        name = str(name or code)
        from PyQt5.QtWidgets import QMenu
        menu = QMenu(self)
        act = menu.addAction(
            ("删除自选" if code in self._watchlist else "加入自选") + f" [{name}]")
        chosen = menu.exec_(pos)
        if chosen == act:
            self._toggle_watch_stock(code, name)

    # ── 健康体检：开机后 + 每交易日 09:20（只读，2 次/天）──────────────
    def _init_health_check(self):
        self._health_timer = QTimer(self)
        self._health_timer.setSingleShot(True)
        self._health_timer.timeout.connect(self._on_health_check_timer)
        self._health_last_premarket = ""
        QTimer.singleShot(8000, self._on_health_check_boot)

    def _on_health_check_boot(self):
        """开机/盘前二选一：09:20~15:00 启动直接算当日盘前体检，避免两份重复报告。"""
        try:
            from engine import health_check as hc
            now = hc.now_cn()
            today = now.strftime("%Y%m%d")
            in_pre = (hc.is_trade_day(now) and (now.hour, now.minute) >= (9, 20)
                      and now.hour < 15 and self._health_last_premarket != today)
            if in_pre:
                self._run_health_check("premarket")
                self._health_last_premarket = today
            else:
                self._run_health_check("boot")
            self._schedule_health_timer()
        except Exception:
            self._run_health_check("boot")
            try:
                self._schedule_health_timer()
            except Exception:
                pass

    def _schedule_health_timer(self):
        try:
            from engine import health_check as hc
            now = hc.now_cn()
            nxt = hc.next_check_dt(now)
            ms = max(1000, int((nxt - now).total_seconds() * 1000))
            self._health_timer.start(min(ms, 86400000))
        except Exception:
            self._health_timer.start(3600000)

    def _on_health_check_timer(self):
        try:
            from engine import health_check as hc
            now = hc.now_cn()
            if hc.is_trade_day(now):
                self._run_health_check("premarket")
                self._health_last_premarket = now.strftime("%Y%m%d")
            self._schedule_health_timer()
        except Exception:
            try:
                self._health_timer.start(3600000)
            except Exception:
                pass

    def _health_auto_repair(self, rep):
        """只修复白名单里安全的“该跑没跑”：scheduler / 4 个定时器 / 昨日预筛选补跑。

        规则：每条每天最多尝试一次；不改数据文件/不联网/不发推送/不自动更新。
        昨日预筛选是长任务：只允许交易日 09:20-09:30、任务已启用；用后台线程调用
        既有 scheduler._auto_trigger_post_market（不新写扫描逻辑），3 分钟后复查一次。
        """
        try:
            from engine import health_check as hc
            now = hc.now_cn()
            today = now.strftime("%Y%m%d")
        except Exception:
            return False
        done = getattr(self, "_health_repair_done", None)
        if done is None:
            done = self._health_repair_done = {}
        timer_attrs = {"_index_quote_timer", "_overview_concept_timer",
                       "_emotion_intraday_timer", "_detect_timer"}
        did = False
        for it in rep.get("items", []):
            if it.get("tier") != "core" or it.get("status") != "fail":
                continue
            _id = str(it.get("id") or "")
            _key = today + ":" + _id
            if _key in done:
                continue
            try:
                if _id == "scheduler":
                    sch = getattr(self, "scheduler", None)
                    if sch is not None and not getattr(sch, "is_running", False) and hasattr(sch, "start"):
                        sch.start()
                        done[_key] = today
                        did = True
                        self._log("[体检] 自动恢复：已重新启动调度器")
                elif _id in timer_attrs:
                    t = getattr(self, _id, None)
                    if t is not None and hasattr(t, "start") and not t.isActive():
                        t.start()
                        done[_key] = today
                        did = True
                        self._log("[体检] 自动恢复：已启动 " + str(it.get("title", _id)))
                elif _id == "prescreen":
                    sch = getattr(self, "scheduler", None)
                    in_window = (now.hour == 9 and 20 <= now.minute < 30)
                    if not in_window or sch is None:
                        continue
                    if not bool(getattr(sch, "task_enabled", {}).get("post_market", True)):
                        continue
                    try:
                        from domain.calendar import previous_trade_day
                        pv = previous_trade_day(now).strftime("%Y%m%d")
                    except Exception:
                        continue
                    # 只调用既有自动盘后入口；放到 daemon 线程，避免全市场扫描卡死主界面
                    import threading as _threading
                    _th = _threading.Thread(
                        target=getattr(sch, "_auto_trigger_post_market", lambda *a: None),
                        args=("体检自动补跑", pv), daemon=True)
                    _th.start()
                    done[_key] = today
                    did = True
                    self._log(f"[体检] 自动恢复：已后台补跑 {pv} 盘后预筛选，3 分钟后复查")
                    QTimer.singleShot(180000, lambda: self._run_health_check("premarket"))
            except Exception as e:
                try:
                    self._log(f"[体检] 自动恢复失败 {it.get('title', '')}: {e}")
                except Exception:
                    pass
        return did

    def _update_health_chip(self, rep):
        """刷新左上角状态摘要：核心失败红、核心待检黄、全绿绿（不显示“体检”字样）。"""
        btn = getattr(self, "_left_health_btn", None)
        if btn is None:
            return
        core = (rep or {}).get("core_status", "")
        cc = (rep or {}).get("core_counts", {})
        c = (rep or {}).get("counts", {})
        if core == "fail":
            txt, col = "● 核心异常", "#f85149"
        elif core == "warn":
            txt, col = "● 核心待检", "#d29922"
        elif core == "pass":
            txt, col = "● 核心通过", "#2ea043"
        else:
            txt, col = "● 状态未检", "#8b949e"
        if core == "pass" and c.get("warn", 0):
            txt += f" · 次要 {c.get('warn')} 提醒"
        try:
            btn.setText(txt + "  ›")
            btn.setStyleSheet("text-align:left; padding:6px 10px; border:none; font-size:13px; "
                              "font-weight:bold; color:" + col + ";")
            btn.setToolTip(
                f"点击查看完整状态 · 最近 {rep.get('at', '')} · 核心 绿 {cc.get('pass', 0)} / 红 {cc.get('fail', 0)}")
        except Exception:
            pass

    def _show_health_report(self):
        """点状态摘要：显示最近一次完整状态（不写 [体检] 前缀）；可在这里重新检测数据源。"""
        rep = getattr(self, "_last_health_report", None)
        if not rep:
            QMessageBox.information(self, "状态", "尚无体检报告；开机 8 秒后或交易日 09:20 生成。")
            return
        emoji = {"pass": "🟢", "warn": "🟡", "skip": "🟡", "fail": "🔴"}
        lines = [f"{rep.get('at', '')} · {rep.get('trigger', '')}", ""]
        core_items = [it for it in rep.get("items", []) if it.get("tier") == "core"]
        sec_items = [it for it in rep.get("items", []) if it.get("tier") != "core"]
        lines.append("───── 核心 ─────")
        for i, it in enumerate(core_items, 1):
            lines.append(f"{emoji.get(it.get('status'), '⚪')} [核心] {i}. {it.get('title','')}：{it.get('detail','')}")
        lines.append("")
        lines.append("───── 次要 ─────")
        for i, it in enumerate(sec_items, len(core_items) + 1):
            lines.append(f"{emoji.get(it.get('status'), '⚪')} {i}. {it.get('title','')}：{it.get('detail','')}")
        lines.append("")
        lines.append("完整报告：logs/health/latest.json")
        mb = QMessageBox(self)
        mb.setWindowTitle("状态")
        mb.setText("\n".join(lines))
        _redetect = mb.addButton("重新检测", QMessageBox.ActionRole)
        mb.addButton("关闭", QMessageBox.AcceptRole)
        mb.exec_()
        if mb.clickedButton() is _redetect:
            self._on_detect_check()

    def _run_health_check(self, trigger="boot"):
        try:
            from engine import health_check as hc
            rep = hc.collect_report(self, trigger, now=hc.now_cn())
            # 白名单自动修复：只处理“停了”的安全项（调度器/定时器），每天最多一次；
            # 预筛选补跑等较重动作留给后续单独接入，避免体检自动触发长任务阻塞主线程。
            if rep.get("core_status") == "fail":
                try:
                    if self._health_auto_repair(rep):
                        rep = hc.collect_report(self, trigger, now=hc.now_cn())
                except Exception:
                    pass
            hc.write_report(rep)
            self._last_health_report = rep
            self._update_health_chip(rep)
            c = rep.get("counts", {})
            prefix = "开机体检" if trigger == "boot" else "盘前体检"
            # 按 tier 排序后逐项贴日志：灯在 [体检] 后、序号前，核心带 [核心]
            _emoji = {"pass": "🟢", "warn": "🟡", "skip": "🟡", "fail": "🔴"}
            self._log(f"[体检] ───── {prefix} {rep.get('at', '')} ─────")
            for _i, it in enumerate(rep.get("items", []), 1):
                _tag = " [核心]" if it.get("tier") == "core" else ""
                self._log(f"[体检] {_emoji.get(it.get('status'), '⚪')}{_tag} {_i}. "
                          f"{it.get('title', '')}：{it.get('detail', '')}")
            core = rep.get("core_status", "")
            cc = rep.get("core_counts", {})
            summary = (f"{prefix}: 核心通过 {cc.get('pass', 0)} | 核心异常 {cc.get('fail', 0)} | "
                       f"提醒 {c.get('warn', 0)} | 异常 {c.get('fail', 0)}")
            self._log("[体检·汇总] " + summary)
            if core == "fail":
                self._log("[体检] !!! 核心体检未通过：请先处理上面标 🔴 [核心] 的项 !!!")
            if getattr(self, "_status", None) is not None and rep.get("overall") in ("fail", "warn"):
                self._status.showMessage(summary + "（详情 logs/health/latest.json）", 10000)
            return rep
        except Exception as e:
            try:
                self._log(f"[体检] 执行失败: {e}")
            except Exception:
                pass
            return None

    def _apply_refresh_intervals(self):
        """保存设置后立即套用 4 个刷新节拍（仅盘中生效；贪恐固定计算时点不变）。"""
        try:
            self._index_quote_timer.setInterval(int(get_setting(self._settings, "refresh/index_minutes")) * 60000)
        except Exception:
            pass
        try:
            self._overview_concept_timer.setInterval(int(get_setting(self._settings, "refresh/concept_minutes")) * 60000)
        except Exception:
            pass
        try:
            self._emotion_intraday_timer.setInterval(int(get_setting(self._settings, "refresh/emotion_minutes")) * 60000)
        except Exception:
            pass
        try:
            self._detect_timer.setInterval(int(get_setting(self._settings, "refresh/detect_minutes")) * 60000)
        except Exception:
            pass

    # ── 四大指数报价/家数（公开数据，后台拉取）──────────────────────────────
    _INDEX_QUOTE_MS = 10 * 60 * 1000        # 盘中每 10 分钟一次

    def _init_index_quote_timer(self):
        """常开定时器：盘中每 10 分钟在后台拉一次指数报价与涨跌家数。

        只读公开接口、失败静默；非交易时段降为「每小时兜底一次」，避免无谓联网。
        """
        self._index_quotes = {}
        self._index_quote_worker = None
        timer = QTimer(self)
        try:
            timer.setInterval(int(get_setting(self._settings, "refresh/index_minutes")) * 60000)
        except Exception:
            timer.setInterval(self._INDEX_QUOTE_MS)
        timer.timeout.connect(self._refresh_index_quotes)
        timer.start()
        self._index_quote_timer = timer
        QTimer.singleShot(1200, self._refresh_index_quotes)   # 启动后先取一次

    def _refresh_index_quotes(self):
        """发起一次后台拉取（已有在跑就跳过，避免叠加）。

        盘中：每个定时器周期都拉（10 分钟一次）；
        非交易时段：有数据后降到 30 分钟一次兜底，**但拿到数据之前每次都尝试**
        （否则启动那次会被节流挡掉，家数永远空着）。
        """
        worker = getattr(self, "_index_quote_worker", None)
        if worker is not None and worker.isRunning():
            return
        from engine import market_session
        try:
            phase = market_session.intraday_phase(datetime.now())
            trading = phase not in (market_session.OFF_DAY,)
        except Exception:
            trading = True
        now = datetime.now()
        last = getattr(self, "_index_quotes_ts", None)
        have = bool(getattr(self, "_index_quotes", None))
        if not trading and have and last is not None:
            if (now - last).total_seconds() < 30 * 60:
                return
        w = IndexQuoteWorker(self, tdx_path=getattr(self, "_tdx_path", ""),
                             provider=getattr(self, "provider", None))
        w.sig_ok.connect(self._on_index_quotes)
        w.finished.connect(lambda: setattr(self, "_index_quote_worker", None))
        self._index_quote_worker = w
        self._index_quotes_ts = now
        w.start()

    def _on_index_quotes(self, rows):
        """后台结果回主线程：缓存并刷新总览（指数行含上涨/下跌家数）。"""
        if not isinstance(rows, dict):
            return
        self._index_quotes = rows
        try:
            self._refresh_overview_card()
        except Exception as e:
            self._log(f"[指数] 总览刷新失败: {e}")

    def _emotion_panel_visible(self) -> bool:
        """V2 面板是否正在屏幕上：没打开过 / 切回 K 线 / 离屏（测试）都为 False。"""
        panel = getattr(self, "_emotion_panel", None)
        try:
            return bool(panel is not None and panel.isVisible())
        except Exception:
            return False

    def _emotion_intraday_tick(self) -> bool:
        """盘中定时计算/刷新；盘后兜底补算序列；不在时段就空转。

        【定时】每个交易日 10:30 / 11:30 / 13:30 / 14:30 各算一次（不管面板是否可见），
        保证盘中序列有规律地推进，推送/记录也能拿到最新值。
        【刷新】盘中打开贪恐面板时刷新一次；距上次计算不足 15 分钟则直接用缓存，不重算。
        【盘后】15:05 之后检查序列是否落后于本地日线并补算：分钟线下载可能长时间
        阻塞「数据下载完成」后置链路，这里用常开定时器保证每天都能补齐。
        【口径】当日值只叠加在面板内存里（不写 series.jsonl），收盘补算完成后
        序列里的定稿行优先（见 EmotionPanel._rows_with_intraday）。
        """
        if getattr(self, "emotion_service", None) is None:
            return False
        from engine import market_session
        now = datetime.now()
        phase = market_session.intraday_phase(now)
        if phase == market_session.OFF_DAY:
            return False
        # 1) 定时点：10:30/11:30/13:30/14:30 各算一次（11:30 处于 LUNCH 边界，放在 phase 前）
        slot = self._emotion_due_slot(now)
        if slot:
            self._start_emotion_intraday(now, slot=slot)
            return True
        # 2) 盘后（15:05 之后）：兜底补算序列
        if phase not in (market_session.AM, market_session.PM):
            if market_session.finalize_cutoff_reached(now):
                self._maybe_after_close_emotion()
            return False
        # 3) 盘中：面板可见时刷新（距上次计算 < 15 分钟用缓存，不重算）
        panel = getattr(self, "_emotion_panel", None)
        if panel is None:
            return False
        # 先把已有快照推给面板（刚打开就能看到当日值），再决定要不要重算
        self._push_emotion_intraday_to_panel()
        if not self._emotion_panel_visible():
            return True
        if self._emotion_recent_run(now):
            return True
        self._start_emotion_intraday(now)
        return True

    def _emotion_due_slot(self, now):
        """到点返回 slot 标识（'1030' 等）；不在窗口内或今天已算过返回 None。"""
        done = self.__dict__.get("_emotion_slots_done") or {}
        today = now.strftime("%Y%m%d")
        for h, m in self._EMOTION_SLOTS:
            start = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if start <= now < start + timedelta(minutes=self._EMOTION_SLOT_WINDOW_MIN):
                slot = "%02d%02d" % (h, m)
                if done.get(slot) != today:
                    return slot
        return None

    def _emotion_recent_run(self, now):
        """距上次盘中计算是否不足 15 分钟（打开面板刷新的节流判据）。"""
        last = self.__dict__.get("_emotion_intraday_last_run")
        if last is None:
            return False
        try:
            return (now - last).total_seconds() < self._EMOTION_MIN_GAP_S
        except Exception:
            return False

    def _start_emotion_intraday(self, now, slot=None):
        """启动一次盘中计算并记录时间/已算定时点；有任务在跑则跳过。"""
        worker = self.__dict__.get("_emotion_worker")
        if worker is not None and worker.isRunning():
            return False
        self._start_emotion_calc(mode="intraday", quiet=True)
        self._emotion_intraday_last_run = now
        if slot:
            done = self.__dict__.get("_emotion_slots_done")
            if done is None:
                done = {}
                self._emotion_slots_done = done
            done[slot] = now.strftime("%Y%m%d")
        return True

    def _push_emotion_intraday_to_panel(self):
        """把已有/落盘的当日盘中快照推给面板（只读缓存与文件，不重算、不阻塞）。"""
        panel = getattr(self, "_emotion_panel", None)
        service = getattr(self, "emotion_service", None)
        if panel is None or service is None:
            return
        today = datetime.now().strftime("%Y%m%d")
        try:
            snap = service.intraday_cache.peek(today)
            if snap is None:
                snap = service.intraday_cached()
        except Exception:
            return
        # 快照不是当日的（隔夜残留 / 上一轮落盘）就不往面板里叠
        from engine import intraday_store
        if not intraday_store.is_current_day(snap, today):
            return
        try:
            panel.set_intraday_snap(snap)
        except Exception as e:
            self._log(f"[贪恐V2] 面板盘中值刷新失败: {e}")
        # 总览卡的涨跌停/贪恐大字也跟着刷新（盘中快照里有当日涨跌停家数与封板率）
        try:
            self._refresh_overview_card()
        except Exception:
            pass

    def _on_emotion_auto_done(self):
        """盘后补算完成 → 面板重读序列（当日定稿行会顶掉内存里的半日值）。"""
        worker = self.sender()
        self._emotion_auto_worker = None
        if getattr(worker, "completed_today", False):
            day = str(getattr(worker, "local_date", "") or "")
            if day:
                self._emotion_after_close_done_day = day
        if not getattr(worker, "did_work", True):
            return
        panel = getattr(self, "_emotion_panel", None)
        if panel is None:
            return
        try:
            panel.refresh()
        except Exception as e:
            self._log(f"[贪恐V2] 面板刷新失败: {e}")

    def _start_emotion_calc(self, mode=None, quiet=False):
        """「计算」按钮 / 盘中补算 / 盘后补算的 V2 执行入口（都在后台线程里跑）。"""
        service = getattr(self, "emotion_service", None)
        if service is None:
            return
        worker = getattr(self, "_emotion_worker", None)
        if worker is not None and worker.isRunning():
            self._log("[贪恐V2] 已在计算中，忽略本次请求")
            return
        if mode is None:
            from engine.emotion import intraday as _intraday
            mode = "intraday" if _intraday.in_session() else "after_close"
        worker = EmotionWorker(service, mode, parent=self)
        self._emotion_worker = worker
        if self._track_task("贪恐V2计算", kind="fg", weight=1, thread=worker) is None:
            self._emotion_worker = None
            if not quiet:
                self._log("[贪恐V2] 当前重任务较多，已顺延")
            return
        worker.sig_log.connect(self._log)
        worker.sig_skip.connect(self._log)
        worker.sig_result.connect(self._on_emotion_result)
        worker.sig_done.connect(lambda: setattr(self, "_emotion_worker", None))
        worker.start()

    def _maybe_after_close_emotion(self):
        """盘后兜底：序列落后于本地日线时后台补算（幂等；不依赖数据下载完成事件）。

        分钟线下载可能长时间阻塞「数据下载完成」后的后置链路，导致贪恐序列一直
        不更新；常开定时器每 2 分钟 tick 一次，这里在盘后检查并补齐。

        注意：`needs_after_close()` 会经 `get_latest_date()` 全量扫描 5000+ 个 .day
        文件（热缓存数百 ms，磁盘繁忙时可达 10s+）。绝不能在这个 UI 定时槽里直接
        调用；统一交给 EmotionWorker 的后台线程完成“检查 + 补算”。
        """
        service = getattr(self, "emotion_service", None)
        if service is None:
            return
        now = datetime.now()
        today = now.strftime("%Y%m%d")
        if getattr(self, "_emotion_after_close_done_day", "") == today:
            return
        try:
            from domain.calendar import is_trade_day
            if not is_trade_day(now):
                return
        except Exception:
            pass
        try:
            from engine import market_session
            if not market_session.finalize_cutoff_reached(now):
                return
        except Exception:
            pass
        self._maybe_auto_refresh_emotion(quiet_skip=True)

    def _maybe_auto_refresh_emotion(self, quiet_skip=False):
        """数据下载完成后，后台补算贪恐 V2 序列（一天一次，序列已最新就跳过）。"""
        if getattr(self, "emotion_service", None) is None:
            return
        if getattr(self, "_emotion_after_close_done_day", "") == datetime.now().strftime("%Y%m%d"):
            return
        worker = getattr(self, "_emotion_auto_worker", None)
        if worker is not None and worker.isRunning():
            self._log("[贪恐V2] 已在补算中，跳过本次自动刷新")
            return
        worker = EmotionWorker(self.emotion_service, "after_close", parent=self)
        self._emotion_auto_worker = worker
        if self._track_task("贪恐V2自动补算", kind="fg", weight=1, thread=worker) is None:
            self._emotion_auto_worker = None
            self._log("[贪恐V2] 当前重任务较多，自动补算顺延")
            return
        worker.sig_log.connect(self._log)
        if not quiet_skip:
            worker.sig_skip.connect(self._log)
        worker.sig_done.connect(self._on_emotion_auto_done)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_fg_result(self, r):
        # 中栏贪恐条已删除，V1 结果不再显示（保留签名以兼容 FGWorker 信号连接）
        pass

    def _show_cached_fg(self):
        # 中栏贪恐条已删除，只走 V2（V1 无显示位）
        self._show_emotion_cached()

    def _maybe_auto_refresh_fg(self):
        """数据下载完成后，在后台补充最新交易日的贪恐指数。"""
        worker = getattr(self, "_fg_auto_worker", None)
        if worker is not None and worker.isRunning():
            self._log("[贪恐] 已在后台计算中，跳过自动刷新")
            return
        worker = FGAutoWorker(self.fg_engine, parent=self)
        self._fg_auto_worker = worker
        if self._track_task("贪恐自动计算", kind="fg", weight=1, thread=worker) is None:
            self._fg_auto_worker = None
            self._log("[贪恐] 当前重任务较多，自动计算顺延")
            return
        worker.sig_log.connect(self._log)
        worker.sig_skip.connect(self._log)
        worker.sig_result.connect(self._on_fg_result)
        worker.sig_done.connect(lambda: setattr(self, "_fg_auto_worker", None))
        worker.start()

    def _invalidate_provider_caches(self):
        """下载完成后清掉 provider 日期/列表缓存，避免主线程/后台读到旧值。"""
        providers = [self.provider] + getattr(self.fg_engine, "_fallback_providers", [])
        seen = set()
        for p in providers:
            if id(p) in seen:
                continue
            seen.add(id(p))
            for obj in (p, getattr(p, "_local", None)):
                if obj is not None and hasattr(obj, "invalidate_caches"):
                    try:
                        obj.invalidate_caches()
                    except Exception:
                        pass

    def _notify_post_download(self, source, start_minute=False, audit_after=False,
                              minute_start="", minute_end=""):
        """下载完成后的统一后置入口：防抖 + 缓存失效 + 名称/分钟线/贪恐顺延。

        audit_after=True：一键维护开启自动分钟线时，审查/去重由分钟线线程
        在下载完成后执行（本入口只负责把标记传下去）。
        minute_start/minute_end 非空表示区间模式（一键维护设了区间），透传给分钟线。
        """
        now = time.monotonic()
        last = getattr(self, "_last_post_download_ts", 0.0)
        if last and now - last < 0.5:
            self._log(f"[后置] {source} 与上次完成间隔过短，合并触发")
            return
        self._last_post_download_ts = now
        self._invalidate_provider_caches()
        self._refresh_stock_names_after_download()
        if start_minute:
            if minute_start or minute_end:
                # 区间模式透传区间；非区间调用形式保持现状，避免破坏既有桩
                self._auto_start_minute_download(
                    audit_after=audit_after, start_date=minute_start, end_date=minute_end)
            elif audit_after:
                self._auto_start_minute_download(audit_after=True)
            else:
                self._auto_start_minute_download()
        self._maybe_auto_refresh_fg()
        # 【特殊备注：可回滚·贪恐V2】日线落地后补算 V2 序列（一天一次，幂等）
        self._maybe_auto_refresh_emotion()

    def _refresh_stock_names_after_download(self):
        """下载完成后刷新股票名称表：转入后台线程联网拉取，避免主线程卡顿。"""
        self._start_background_name_refresh()

    def _start_background_name_refresh(self):
        """后台刷新名称表（联网部分在线程执行；UI 只读本地缓存，天然不卡主线程）。"""
        try:
            worker = getattr(self, "_name_refresh_worker", None)
            if worker is not None and worker.isRunning():
                return
            sched = getattr(self, "scheduler", None)
            if sched is None or not hasattr(sched, "_refresh_stock_name_table"):
                return
            w = NameRefreshWorker(sched, parent=self)
            self._name_refresh_worker = w
            w.finished.connect(self._on_name_refresh_finished)
            w.start()
        except Exception:
            pass  # 桩/未初始化实例（测试或早期启动）下安全跳过

    def _on_name_refresh_finished(self):
        """名称表刷新完成：恢复引用并重绘当前底部面板（新名称/ST 状态即时可见）。"""
        w = self.sender()
        if w is not None:
            if getattr(self, "_name_refresh_worker", None) is w:
                self._name_refresh_worker = None
            w.deleteLater()
        try:
            if getattr(self, "_bottom_mode", None) == "watchlist":
                self._populate_wl_table()
            elif getattr(self, "_bottom_mode", None) == "prescreen":
                self._populate_pre_table()
        except Exception:
            pass

    def _get_cached_latest_date(self):
        """读取底部状态栏缓存的数据日期，避免在主线程全盘扫 .day。"""
        text = getattr(self, "_system_status_text", "") or ""
        m = re.search(r"数据日期:\s*(\d{8})", text)
        if m:
            return m.group(1)
        return ""

    def _on_sched_toggle(self):
        if self.scheduler.is_running:
            self.scheduler.stop()
            self._settings.setValue("arch/enabled", False)
        else:
            self.scheduler.start()
            self._settings.setValue("arch/enabled", True)
        self._sync_sched_button()
        self._update_status()

    def _sync_sched_button(self):
        """同步定时调度按钮与 scheduler 状态。"""
        sched = getattr(self, "scheduler", None)
        running = bool(getattr(sched, "is_running", False))
        btn = getattr(self, "_sched_btn", None)
        if btn is not None:
            btn.setText("定时调度：已启动" if running else "定时调度：已停止")
        self._style_sched_btn()

    def _on_task_config(self):
        from ui.task_config_dialog import TaskConfigDialog
        dlg = TaskConfigDialog(self)
        dlg.exec_()

    def _previous_close_for_date(self, code, date_str, adjust_mode):
        try:
            df = self.provider.get_kline(code, 800, adjust=adjust_mode)
            if df is None or len(df) < 2:
                return None
            dates = [str(d) for d in df["date"].values]
            target = str(date_str)
            for i, d in enumerate(dates):
                if d == target or d[:8] == target:
                    if i > 0:
                        return float(df.iloc[i - 1]["close"])
                    return None
            # 当日实时 K 尚未写盘时，双击的是「今日」动态 K 线：
            # 昨收基准应取本地最新一条日线收盘价，而不是返回 None 导致百分比失真。
            try:
                last_date = str(dates[-1])
                if target >= last_date:
                    return float(df.iloc[-1]["close"])
            except Exception:
                pass
        except Exception:
            return None
        return None

    @staticmethod
    def _close_on_date(df, target):
        """取日线某日收盘价；日期兼容 20260616 / 2026-06-16 两种写法。"""
        try:
            dates = [str(d) for d in df["date"].values]
            closes = list(df["close"].values)
        except Exception:
            return None
        key = str(target).replace("-", "")[:8]
        if not key:
            return None
        for d, c in zip(dates, closes):
            if d.replace("-", "")[:8] == key:
                try:
                    value = float(c)
                except (TypeError, ValueError):
                    return None
                return value if value > 0 else None
        return None

    def _intraday_price_scale(self, code, date_str, adjust_mode):
        """当日「复权收盘 / 未复权收盘」折算比，给分时/分钟图的均价线用。

        amount / volume 天然是未复权口径，基准昨收却是复权后的；不折算均价线会
        整条平移 (1/k - 1)，纵轴跟着虚高。取不到当日日线（盘中当日 K 还没写盘）
        返回 1.0，与「基准取最新本地收盘」保持一致。
        """
        mode = str(adjust_mode or "")
        if mode in ("", "none"):
            return 1.0
        try:
            raw = self.provider.get_kline(code, 800, adjust="none")
            adj = self.provider.get_kline(code, 800, adjust=mode)
            if raw is None or adj is None or len(raw) == 0 or len(adj) == 0:
                return 1.0
            raw_close = self._close_on_date(raw, str(date_str))
            adj_close = self._close_on_date(adj, str(date_str))
            if not raw_close or not adj_close or raw_close <= 0 or adj_close <= 0:
                return 1.0
            k = adj_close / raw_close
            if not math.isfinite(k) or k <= 0.0 or k >= 1e6:
                return 1.0
            return float(k)
        except Exception:
            return 1.0

    def _on_kline_double_clicked(self, code, name, date_str):
        """Double-click daily candle: replace lower-right log with minute chart."""
        self._open_minute_panel(code, name, date_str)

    def _open_minute_panel(self, code, name, date_str):
        """按 (股票, 交易日) 打开/切换右下角分时面板（双击与滚轮切日共用）。"""
        try:
            from data.minute_provider import MinuteProvider
            from ui.intraday_panel import IntradayPanel
            adj = get_setting(self._settings, "adj_mode")
            adj_map = {"前复权": "qfq", "后复权": "hfq", "不复权": "none"}
            adjust_mode = adj_map.get(adj, "qfq")
            baseline_close = self._previous_close_for_date(code, date_str, adjust_mode)
            price_scale = self._intraday_price_scale(code, date_str, adjust_mode)
            prov = MinuteProvider(self._tdx_path)
            panel = getattr(self, "_minute_panel", None)
            is_dark = get_setting(self._settings, "theme") == "深色"
            if panel is None:
                panel = IntradayPanel(code, name, date_str, prov,
                                      rt_provider=self.provider,
                                      adjust_mode=adjust_mode,
                                      baseline_close=baseline_close,
                                      price_scale=price_scale,
                                      parent=self, is_dark=is_dark)
                panel.sig_close.connect(self._close_minute_panel)
                panel.sig_step_day.connect(self._step_minute_day)
                self._minute_panel = panel
                self._right_bottom_stack.addWidget(panel)
            else:
                panel.load_stock(code, name, date_str, prov, adjust_mode=adjust_mode,
                                 baseline_close=baseline_close,
                                 price_scale=price_scale, rt_provider=self.provider)
            self._right_bottom_stack.setCurrentWidget(panel)
            # K 线跟着指到这一天：竖线在该日、横线在 (开盘+收盘)/2
            kline = getattr(self, "_kline", None)
            if kline is not None:
                kline.focus_day(date_str)
            # 双击历史日 K 而本地没有该日 1 分钟数据：像通达信一样直接后台补这一只这一天，
            # 不让用户去数据窗口手工填日期/确认；下载完自动重开本面板。
            try:
                has = False
                dfm = prov.get_minute_kline(code, 1, date_str, "none")
                has = dfm is not None and len(dfm) > 0
                if not has:
                    self._auto_fetch_intraday_minute(code, name, date_str)
            except Exception:
                pass
        except Exception as e:
            self._log(f"[Minute K-line] open failed: {e}")

    def _auto_fetch_intraday_minute(self, code, name, date_str):
        """分时缺该日 1 分钟数据 → 只补这一只/这一天（复用 MinuteDownloadWorker，不弹确认）。"""
        key = (str(code), str(date_str))
        tried = getattr(self, "_auto_minute_tried", None)
        if tried is None:
            tried = self._auto_minute_tried = set()
        w = getattr(self, "_auto_minute_worker", None)
        if w is not None and w.isRunning():
            return
        if key in tried:
            return
        tried.add(key)   # 失败/无数据也不再自动重复请求，避免死循环
        try:
            from engine.minute_process_worker import MinuteDownloadProcessWorker as MinuteDownloadWorker
            from engine.minute_downloader import _market_sub
            from engine.downloader import is_download_active
            if is_download_active():
                self._log("[分时] 有下载在进行，暂不自动补该日分钟（让位给手动下载）")
                return
            self._log(f"[分时] 本地无 {date_str} 分钟数据，自动补取 {code} ...")
            try:
                panel = getattr(self, "_minute_panel", None)
                if panel is not None:
                    panel._hint.setText("正在自动加载该日 1 分钟数据 ...")
            except Exception:
                pass
            w = MinuteDownloadWorker(self._tdx_path, [1], start_date=date_str,
                                     end_date=date_str,
                                     stock_list=[(code, _market_sub(code))], parent=self,
                                     use_global_lock=False)   # 小补数不抢全市场下载锁
            w.sig_log.connect(lambda m: self._log("[分时] " + str(m)))
            w.sig_finished.connect(self._on_auto_intraday_minute_done)
            self._auto_minute_worker = w
            w.start()
        except Exception as e:
            self._log(f"[分时] 自动补分钟数据失败: {e}")

    def _abort_auto_intraday_minute(self):
        """用户开始手动分钟线下载时，先停掉自动分时小补数，手动任务优先。"""
        w = getattr(self, "_auto_minute_worker", None)
        if w is not None and w.isRunning():
            try:
                w.abort()
            except Exception:
                pass

    def _on_auto_intraday_minute_done(self, result):
        """自动补该日分钟数据结束：当前面板若还是这只/这天，就重开一次读本地并显示。"""
        w = self.sender()
        if w is getattr(self, "_auto_minute_worker", None):
            w.deleteLater()
            self._auto_minute_worker = None
        panel = getattr(self, "_minute_panel", None)
        if panel is None:
            return
        code = str(getattr(panel, "_code", "") or "")
        date_str = str(getattr(panel, "_date_str", "") or "").replace("-", "")[:8]
        name = str(getattr(panel, "_name", "") or "")
        if code and date_str:
            self._open_minute_panel(code, name, date_str)

    def _step_minute_day(self, delta):
        """分时图上滚轮：切到相邻交易日（±1），越界就停住。"""
        panel = getattr(self, "_minute_panel", None)
        if panel is None or not delta:
            return
        code = str(getattr(panel, "_code", "") or "")
        name = str(getattr(panel, "_name", "") or "")
        cur = str(getattr(panel, "_date_str", "") or "").replace("-", "")[:8]
        dates = self._kline_dates_for_step()
        if not code or not dates or cur not in dates:
            return
        idx = dates.index(cur) + (1 if delta > 0 else -1)
        if idx < 0 or idx >= len(dates):
            return
        target = dates[idx]
        if target == cur:
            return
        self._log(f"[分时] {code} 切换到 {target}")
        self._open_minute_panel(code, name, target)

    def _kline_dates_for_step(self):
        """当前 K 线窗口里的交易日列表（YYYYMMDD，升序）。"""
        kline = getattr(self, "_kline", None)
        raw = list(getattr(kline, "_dates", None) or [])
        out = []
        for d in raw:
            s = str(d).replace("-", "")[:8]
            if len(s) == 8 and s.isdigit():
                out.append(s)
        return out

    def _close_minute_panel(self):
        stack = getattr(self, "_right_bottom_stack", None)
        log_area = getattr(self, "_log_area", None)
        panel = getattr(self, "_minute_panel", None)
        if panel is not None and hasattr(panel, "stop"):
            panel.stop()
        kline = getattr(self, "_kline", None)
        if kline is not None:
            kline.clear_focus()      # 关掉分时 → 收起 K 线上的定格十字线
        if stack is not None and log_area is not None:
            stack.setCurrentWidget(log_area)

    # ── 【特殊备注：可回滚·贪恐V2】贪恐 V2 面板的显示 / 返回（新增约 28 行）──
    # 只在用户点贪恐条的「V2」时按需创建，不打开就完全不占内存；
    # 回退：删掉本段两个方法 + 贪恐条上的 _fg_v2_btn 即可。
    def _show_emotion_v2(self):
        """把左列内容栈切到贪恐 V2 面板（首次按需构建，之后复用同一个实例）。"""
        stack = getattr(self, "_content_stack", None)
        if stack is None:
            return
        panel = getattr(self, "_emotion_panel", None)
        if panel is None:
            from ui.emotion_panel import EmotionPanel
            panel = EmotionPanel(
                parent=self,
                is_dark=get_setting(self._settings, "theme") == "深色",
                data_dir=self._tdx_path,
                provider=self.provider,
                v1_loader=self.fg_engine.load_history,
                log_cb=self._log,
                settings=self._settings,   # 【特殊备注：可回滚·概念追踪】概念页读数据源 Key
            )
            panel.sig_close.connect(self._close_emotion_v2)
            self._emotion_panel = panel
            stack.addWidget(panel)
        panel.refresh()
        stack.setCurrentWidget(panel)
        # 【特殊备注：可回滚·贪恐V2】打开就补一次当日实时值（不在盘中时段时这行是空转）
        self._emotion_intraday_tick()

    def _close_emotion_v2(self):
        """情绪面板「返回」→ 切回总览卡片（K 线在右列独立，不再切换）。"""
        stack = getattr(self, "_content_stack", None)
        if stack is not None:
            stack.setCurrentWidget(self._overview_card)
        self._current_nav_key = "overview"

    def _ensure_emotion_panel(self):
        """懒加载贪恐 V2 面板，返回 panel（失败返回 None）。"""
        panel = getattr(self, "_emotion_panel", None)
        if panel is not None:
            return panel
        stack = getattr(self, "_content_stack", None)
        if stack is None:
            return None
        try:
            from ui.emotion_panel import EmotionPanel
            panel = EmotionPanel(
                parent=self,
                is_dark=get_setting(self._settings, "theme") == "深色",
                data_dir=self._tdx_path,
                provider=self.provider,
                v1_loader=self.fg_engine.load_history,
                log_cb=self._log,
                settings=self._settings,
            )
        except Exception as e:
            self._log(f"[贪恐V2] 面板初始化失败: {e}")
            return None
        panel.sig_close.connect(self._close_emotion_v2)
        self._emotion_panel = panel
        stack.addWidget(panel)
        return panel

    def _on_nav_tab(self, key):
        """左侧栏页签开关：切换左列内容栈（总览卡片 / 情绪面板）。"""
        stack = getattr(self, "_content_stack", None)
        if stack is None:
            return
        if key == "overview":
            self._current_nav_key = key
            self._refresh_overview_card()
            stack.setCurrentWidget(self._overview_card)
            return
        panel = self._ensure_emotion_panel()
        if panel is None:
            return
        self._current_nav_key = key
        panel.set_tab(key)
        panel.refresh()
        stack.setCurrentWidget(panel)
        self._emotion_intraday_tick()

    # ── 总览卡片数据组装 ──
    def _refresh_overview_card(self):
        self._overview_card.refresh({
            "fear_greed": self._overview_fg_data(),
            "indices": self._overview_index_data(),
            "limit": self._overview_limit_data(),
            "concept": self._overview_concept_data(),
        })
        # 成分股面板开着 → 跟着本轮刷新再取一次（涨跌幅保持最新）
        try:
            nm = self._overview_card.expanded_concept_name()
            if nm:
                self._start_overview_concept_members_worker(nm)
        except Exception:
            pass

    def _overview_fg_data(self):
        service = getattr(self, "emotion_service", None)
        if service is None:
            return {}
        try:
            view = service.display(wait_s=0.0)
        except Exception:
            return {}
        snap = view.get("snapshot") or {}
        return {"score": snap.get("score"),
                "level": snap.get("level"),
                "trend": snap.get("trend")}

    def _read_index_closes(self, code, market):
        """读本地指数 .day 收盘价 → {date: close}。"""
        import struct
        S = struct.Struct("IIIIIfII")
        path = os.path.join(str(self._tdx_path or ""), "vipdoc", market,
                            "lday", f"{market}{code}.day")
        try:
            raw = open(path, "rb").read()
        except OSError:
            return {}
        if len(raw) < 32 or len(raw) % 32:
            return {}
        closes = {}
        for i in range(len(raw) // 32):
            v = S.unpack(raw[i * 32:(i + 1) * 32])
            closes[str(v[0])] = v[4] / 100.0
        return closes

    def _overview_index_data(self):
        """四大指数：优先用后台拉到的公开行情（含上涨/下跌家数），否则回落本地 .day。

        顺序固定：上证 / 深证成指 / 创业板指 / 沪深300。
        联网失败时家数为 None，卡片只显示点位与涨跌幅，不影响其它功能。
        """
        from engine.index_breadth import INDEX_SECIDS
        live = getattr(self, "_index_quotes", None) or {}
        out = []
        for _secid, name, (code, market) in INDEX_SECIDS:
            row = live.get(code) or {}
            price, pct = row.get("price"), row.get("pct")
            if price is None or pct is None:
                closes = self._read_index_closes(code, market)
                if not closes:
                    continue
                dates = sorted(closes.keys())
                price = closes[dates[-1]]
                prev = closes[dates[-2]] if len(dates) >= 2 else None
                pct = (price / prev - 1.0) * 100.0 if prev else None
            out.append({"name": name, "price": price, "pct": pct,
                        "up": row.get("up"), "down": row.get("down")})
        return out

    def _overview_limit_data(self):
        """涨跌停：优先当日盘中快照（半日口径），否则取序列里最新一天的定稿值。

        字段取自 emotion 序列行的 raw：limit_up_cnt / limit_down_cnt / seal_rate(0~1)。
        seal_rate 在这里换算成百分比（卡片按 "62%" 显示）。
        只读缓存/文件，毫秒级；拿不到返回 {}（卡片显示「—」）。
        """
        raw = None
        service = getattr(self, "emotion_service", None)
        if service is not None:
            today = datetime.now().strftime("%Y%m%d")
            snap = None
            try:
                snap = service.intraday_cache.peek(today)
                if snap is None:
                    snap = service.intraday_cached()
            except Exception:
                snap = None
            from engine import intraday_store
            if snap is not None and intraday_store.is_current_day(snap, today):
                raw = snap.get("raw")
        if not raw:
            try:
                from engine.emotion import store as emo_store
                rows = emo_store.load_series()
            except Exception:
                rows = []
            if rows:
                raw = (rows[-1] or {}).get("raw")
        if not raw:
            return {}
        seal = raw.get("seal_rate")
        try:
            seal = float(seal) if seal is not None else None
        except (TypeError, ValueError):
            seal = None
        if seal is not None and seal <= 1.0:      # 序列里是 0~1 比例 → 百分比
            seal *= 100.0
        return {"up": raw.get("limit_up_cnt"),
                "down": raw.get("limit_down_cnt"),
                "seal_rate": seal}

    def _overview_concept_data(self):
        """Top5 概念：优先当日盘中快照，否则取 days/ 里最新一份定稿。

        数据来自 engine.concept 落盘的板块等权涨跌幅（854 个板块左右）。
        过滤掉新上市板块与覆盖率过低的板块，避免小样本涨跌幅霸榜。
        只读盘（毫秒级），失败返回 {} 不影响其它功能。
        """
        try:
            from engine.concept import store as cstore
        except Exception:
            return {}
        try:
            intraday = cstore.load_intraday()
        except Exception:
            intraday = None
        try:
            day = cstore.latest_day()
        except Exception:
            day = None
        snap = pick_concept_payload(intraday, day)
        # 新快照结构：rows 才是板块明细列表（boards 是计数 int）；旧定稿可能用 boards 列表
        boards = (snap or {}).get("rows")
        if not isinstance(boards, (list, tuple)):
            boards = (snap or {}).get("boards")
        if not isinstance(boards, (list, tuple)):
            boards = []
        return concept_top5(boards)

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        line = "[" + ts + "] " + msg
        area = getattr(self, "_log_area", None)
        if area is not None:
            pending = getattr(self, "_pending_logs", None)
            if pending:
                for p in pending:
                    area.append(p)
                self._pending_logs = []
            area.append(line)
        else:
            pending = getattr(self, "_pending_logs", None)
            if pending is None:
                pending = []
                self._pending_logs = pending
            pending.append(line)
        logging.getLogger("youling.ui").info(line)

    def _set_analysis_status(self, text):
        """更新分析命中统计，并显示在左侧状态区（分析状态行）。"""
        self._analysis_status_text = str(text or "")
        lbl = getattr(self, "_analysis_status_label", None)
        if lbl is not None:
            try:
                lbl.setText(self._analysis_status_text)
            except Exception:
                pass
        self._refresh_left_status_area()

    def _refresh_left_status_area(self):
        """左侧状态区 = 系统状态 + 分析状态，避免互相覆盖。"""
        lines = []
        if self._system_status_text:
            lines.append(self._system_status_text)
        if self._analysis_status_text:
            lines.append("分析状态: " + self._analysis_status_text)
        self._status_area.setPlainText("\n".join(lines))

    def _on_status_worker_done(self, text):
        self._system_status_text = str(text or "")
        self._refresh_left_status_area()
        if getattr(self, "_startup_maintenance_pending", False):
            self._startup_maintenance_pending = False
            self._startup_data_maintenance_check()
        if not getattr(self, "_name_refresh_scheduled", False):
            self._name_refresh_scheduled = True
            if not ("pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST")):
                # 启动后把名称表联网刷新放到后台，界面已用本地缓存先行展示
                QTimer.singleShot(3000, self._start_background_name_refresh)

    @staticmethod
    def _needed_data_date(now):
        """启动自检目标日期：最近一个应已收盘并可下载的交易日(YYYYMMDD)。

        交易日当天 15:30 后目标为当天，其余时间（盘中/盘前/周末/节假日）为前一交易日。
        口径已统一到 domain.calendar.needed_data_date，此处仅保留薄包装，
        供既有调用与测试使用，不要再在此处另写一套判定。
        """
        from domain.calendar import needed_data_date
        return needed_data_date(now)

    def _startup_data_maintenance_check(self):
        """刚打开软件：用状态栏缓存的数据日期判断是否落后，落后则后台自动维护一次。"""
        if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        latest = self._get_cached_latest_date()
        need = self._needed_data_date(datetime.now()) if latest else ""
        if not latest or not need:
            self._log("[启动自检] 暂无法判定本地数据日期，跳过自动维护（可手动一键维护）")
            return
        if latest >= need:
            try:
                from engine.download_manifest import read_universe
                cov = read_universe(self._tdx_path) or {}
            except Exception:
                cov = {}
            if cov.get("severe"):
                self._log(
                    "[启动自检] 本地数据已到 %s，但全市场覆盖仅 %.1f%%（%d/%d），"
                    "建议到「数据」页一键维护" % (
                        latest, float(cov.get("coverage_pct", 0) or 0),
                        int(cov.get("local_count", 0) or 0),
                        int(cov.get("source_count", 0) or 0)))
            else:
                self._log(f"[启动自检] 本地数据已到 {latest}（目标 {need}），无需维护")
            return
        worker = getattr(self, "_startup_download_worker", None)
        if worker is not None and worker.isRunning():
            return
        from engine.downloader import DownloadWorker
        self._log(
            f"[启动自检] 本地数据最新 {latest}，落后于 {need}，"
            "自动后台维护（日线→复权因子→指数→审查/去重）...")
        worker = DownloadWorker(self._tdx_path, mode="smart")
        worker.sig_log.connect(self._log)
        worker.sig_finished.connect(self._on_startup_maintenance_done)
        if self._track_task("启动自动维护", kind="download", weight=3, thread=worker) is None:
            self._log("[启动自检] 已有重任务在运行，本次自动维护取消（可稍后手动一键维护）")
            return
        worker.finished.connect(
            lambda: setattr(self, "_startup_download_worker", None))
        self._startup_download_worker = worker
        self._status.showMessage(f"本地数据落后（最新 {latest}，目标 {need}），正在自动维护...", 5000)
        worker.start()

    def _on_startup_maintenance_done(self, result):
        """启动自动维护结束：记录摘要并刷新状态/缓存。"""
        mode = result.get("mode", "?")
        downloaded = result.get("downloaded", 0)
        failed = result.get("failed", 0)
        xdxr = result.get("xdxr") or {}
        if result.get("error"):
            self._log(f"[启动自检] 自动维护未完成: {result['error']}")
            return
        self._log(
            f"[启动自检] 自动维护完成: 模式 {mode}, 新增 {downloaded}, "
            f"失败 {failed}, 复权因子成功 {xdxr.get('downloaded', 0)}")
        if hasattr(self, "_invalidate_provider_caches"):
            self._invalidate_provider_caches()
        self._refresh_stock_names_after_download()
        self._status.showMessage("启动自动维护完成", 5000)
        self._update_status()

    def _update_status(self):
        """刷新底部状态栏：后台计算，避免 provider 扫描阻塞 UI。"""
        if getattr(self, "_status_worker", None) and self._status_worker.isRunning():
            return  # 已有刷新进行中，跳过本次避免堆积
        provider = self.provider
        sname = self._current_strategy.name if self._current_strategy else "未选择"
        self._status_worker = _StatusWorker(
            provider, sname, type(provider).__name__,
            bool(self.scheduler.is_running), len(self._all_signals), parent=self,
        )
        self._track_task("状态刷新", kind="status", weight=1, thread=self._status_worker)
        self._status_worker.sig_done.connect(self._on_status_worker_done)
        self._status_worker.start()

    def _hint_empty_data_once(self):
        """本地没有任何日线数据时提示先下载全量行情（每次安装只提示一次）。

        新机器拷过去首次启动时 market_data 是空的，若不提示，用户会以为程序卡死。
        """
        try:
            if self._settings.value("hint/empty_data_shown", False, type=bool):
                return
        except Exception:
            return
        has_day = True
        data_dir = str(getattr(self, "_tdx_path", "") or "")
        try:
            d = Path(data_dir)
            has_day = bool(data_dir) and d.is_dir() and next(iter(d.glob("*.day")), None) is not None
        except Exception:
            has_day = True  # 路径异常时按"有数据"处理，避免误报打扰
        if has_day:
            return
        try:
            self._settings.setValue("hint/empty_data_shown", True)
        except Exception:
            pass
        self._log("[首次启动] 未发现本地行情数据，请先在「数据管理」下载全量日线")
        try:
            QMessageBox.information(
                self, "首次使用提示",
                "未在数据目录找到本地行情数据。\n\n"
                f"数据目录：{data_dir}\n\n"
                "请点上方「数据管理」先下载全量日线（约 5GB，首次耗时较长），"
                "数据就绪后扫描/回测/推送才能出结果。\n\n"
                "提示：程序目录不要放在 OneDrive 等同步盘中——"
                "大量小文件写入容易冲突或反复上传。")
        except Exception as e:
            self._log(f"[首次启动] 提示弹窗失败: {e}")


def pick_concept_payload(intraday, day):
    """Top5 概念用哪份数据：盘中快照 intraday.json 或 最新定稿 days/。

    规则：定稿日期 >= 快照日期时用定稿（更权威）；否则用快照（通常日期更新=今天盘中）。
    这样可避免盘中快照过夜后残留、把昨天的半日值盖在今天的定稿上。
    """
    if intraday and day:
        try:
            if str(day.get("date") or "") >= str(intraday.get("date") or ""):
                return day
        except Exception:
            pass
        return intraday
    return day or intraday


_OVERVIEW_CONCEPT_FAMILIES = ("industry", "sub_industry", "concept")
_OVERVIEW_CONCEPT_BAD_WORDS = ("ST", "摘帽", "退市")   # ST板块/摘帽 这类壳资源概念不算热点


def concept_top5(boards, n: int = 5) -> dict:
    """从概念板块明细里挑出涨幅/跌幅前 n（Top5 概念）。

    保留一级行业、细分行业与概念板块（餐饮、稀土永磁、智能电网…）；
    过滤特色/地域（昨日非ST三板表现、沪深300样本股、安徽…）以及
    ST板块 / 摘帽 / 退市 这类壳资源概念。
    """
    picked = []
    for b in boards or ():
        if str(b.get("family") or "") not in _OVERVIEW_CONCEPT_FAMILIES:
            continue
        name = str(b.get("name") or "")
        if any(w in name.upper() for w in _OVERVIEW_CONCEPT_BAD_WORDS):
            continue
        pct = b.get("pct")
        if pct is None or pct != pct:
            continue
        if (b.get("listing_day") or 0) > 0:      # 新上市板块，样本不足
            continue
        # 覆盖率过滤只针对「等权自算」口径；官方指数口径（official_pct 有值）
        # 没有 coverage（=0 不代表样本少，只是没算等权），不能一并滤掉。
        if b.get("official_pct") is None and (b.get("coverage") or 0) < 0.5:
            continue
        picked.append((name, float(pct)))
    if not picked:
        return {}
    picked.sort(key=lambda x: x[1], reverse=True)
    return {"up": picked[:n], "down": sorted(picked[-n:], key=lambda x: x[1])}


def overview_concept_due(now, finalized_day: str = "") -> str:
    """总览 Top5 概念这一刻该做什么：'snapshot'（盘中刷新）/ 'finalize'（盘后定稿）/ ''。

    盘中（09:30~15:05）每 2 分钟生成一次 intraday.json；15:05 之后当天只定稿一次
    （把 days/ 也补上，Top5 的「定稿日」同样往前走）。午休/开盘前/非交易日不跑。
    """
    try:
        from engine import market_session as ms
        phase = ms.intraday_phase(now)
    except Exception:
        return ""
    if phase in (ms.AM, ms.PM, ms.CLOSE_WAIT):
        return "snapshot"
    if phase == ms.POST_CLOSE and finalized_day != now.strftime("%Y%m%d"):
        return "finalize"
    return ""


def analysis_month_noop_reason(stats) -> str:
    """本月扫描「一天都没真正扫」时，把原因讲清楚；真的扫过就返回空串。

    背景：默认是「补缺」策略——已归档的日期会跳过。别人机器上如果整月早就
    扫过，点「扫描本月交易日」会秒完成、只显示「扫描 0 天」，看起来像坏了。
    """
    stats = stats or {}
    scanned = int(stats.get("scanned") or 0)
    if scanned > 0:
        return ""
    error = str(stats.get("error") or "").strip()
    if error:
        return f"扫描过程出错，一天都没扫成：{error}"
    skipped = int(stats.get("skipped") or 0)
    nodata = int(stats.get("nodata") or 0)
    total_days = int(stats.get("total_days") or 0)
    if not total_days:
        return "本月没有可扫描的交易日（含未来日期与非交易日）。"
    if nodata and not skipped:
        return (f"本月 {nodata} 个交易日的本地数据都不够（数据最新日没覆盖到），"
                "所以全部跳过。请先做「数据维护/下载」，补齐后再扫。")
    if skipped:
        extra = f"，其中 {nodata} 天是本地数据不足" if nodata else ""
        return (f"本月 {skipped} 个交易日都已有归档，按「补缺」规则全部跳过{extra}。\n"
                "如果想按当前策略重算整月并覆盖旧归档，请勾上「全量重扫」再点一次。")
    return "本月没有扫描到任何日期（原因未知），请查看日志。"


def _place_window_for_maximize(window, app):
    """show() 之前按可用区域落位。

    否则窗口会按 Qt 默认「2/3 屏」创建（本窗口 sizeHint 1720x1264 超过该阈值），
    紧接着的 showMaximized() 会沿用创建时的旧度量，只铺约 2/3 屏——且 isMaximized()
    仍返回 True；先按可用区域落位后首次最大化即铺满。
    """
    scr = app.primaryScreen()
    if scr is not None:
        window.setGeometry(scr.availableGeometry())


def _default_font_scale_for_screen(screen):
    """按主屏「逻辑可用宽度」给出首次运行的字号缩放默认值。

    物理宽度必须按系统缩放折算：150% 缩放的 2240 屏，逻辑宽度只有约 1493px，
    和 1493px 物理宽的小屏一样挤——只看物理像素会误判成大屏而给 100%，控件被挤爆。
    """
    try:
        width = int(screen.availableGeometry().width())
        dpi = float(screen.logicalDotsPerInch()) or 96.0
    except Exception:
        return 100
    logical_w = width * 96.0 / max(96.0, dpi)
    if logical_w < 1280:
        return 85
    if logical_w < 1440:
        return 95
    return 100


def ensure_default_font_scale(app, settings=None):
    """首次运行写入 font_scale 默认值；已有设置时原样保留（返回 None）。

    写入位置必须与 ui.utils._font_scale_factor 读的同一份 QSettings，
    否则构造期的 fs()/scaled_size() 仍按 100% 算，首屏尺寸会对不上。
    """
    s = settings if settings is not None else QSettings(INI_PATH, INI_FORMAT)
    if s.value("font_scale", None) is not None:
        return None
    pct = 100
    try:
        scr = app.primaryScreen()
    except Exception:
        scr = None
    if scr is not None:
        pct = _default_font_scale_for_screen(scr)
    s.setValue("font_scale", pct)
    return pct


def run_ui(tdx_path="", start_minimized=False):
    """启动界面。

    start_minimized：开机自启动且设置里选了「最小化启动」时为 True（命令行带 --minimized），
    此时不显示主窗口，只驻留托盘；托盘不可用则退回正常显示，避免无入口打开界面。
    """
    from engine.app_settings import configure_settings
    configure_settings(ROOT_DIR)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    try:
        if ICON_FILE.exists():
            app.setWindowIcon(QIcon(str(ICON_FILE)))
    except Exception:
        pass
    ensure_default_font_scale(app)
    window = MainWindow(tdx_path)
    hidden_to_tray = bool(start_minimized) and window.start_hidden_to_tray()
    if not hidden_to_tray:
        _place_window_for_maximize(window, app)
        window.show()
        QTimer.singleShot(0, window.showMaximized)
        # 空数据提示是模态弹窗：最小化启动（后台静默）时不弹，避免打断无人值守的开机启动
        QTimer.singleShot(0, window._hint_empty_data_once)
    QTimer.singleShot(1500, window._check_update_result_once)
    sys.exit(app.exec_())
