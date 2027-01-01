# -*- coding: utf-8 -*-
"""盘中行情面板：分时 / 1 分钟 / 15 分钟统一入口。"""
from datetime import datetime

from PyQt5.QtCore import QEvent, QObject, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from domain.calendar import is_trade_day
from ui.minute_kline_dialog import MinuteKlinePanel
from ui.safe_worker import SafeWorker
from ui.time_share_chart import TimeShareChart
from ui.utils import disable_scroll_on_selectors, fs


MODE_TIME_SHARE = "分时"
MODE_1M = "1 分"
MODE_15M = "15 分"
_REFRESH_INTERVAL_MS = 12000


class _WheelStepFilter(QObject):
    """把分时/分钟图上的滚轮变成「切换交易日」：上滚前一日、下滚后一日。

    图上的滚轮原本会被 pyqtgraph 当成缩放，在分时图里没什么意义；这里统一
    吞掉并发出 sig_step，由面板转发给主窗口去换日。

    """

    sig_step = pyqtSignal(int)
    # 一格滚轮 = 120 单位；触控板一次滑动会连发很多 1~30 的小 delta，
    # 直接按事件个数走会一次跳好几天，所以先累计、够一格才走一天。
    _STEP_UNIT = 120
    # 一次物理滚动（一格）在部分鼠标/Windows 驱动下会连续发多条 Wheel 事件；
    # 旧修复只限“单条事件一天”，多条连续事件仍会各走一天。同一串事件只允许
    # 发出一次切换后进入 250ms 冷却，期间同一串连续事件都不再切日；冷却从
    # emit 返回后才开始计时（重载图表可能阻塞 >250ms，不能用事件到达时间差）。
    # 冷却结束后允许继续滚，不会因为长按/连续滚动而永远锁死。
    _GESTURE_GAP_MS = 250

    def __init__(self, parent=None):
        super().__init__(parent)
        self._acc = 0
        self._stepped = False
        self._gesture_timer = QTimer(self)
        self._gesture_timer.setSingleShot(True)
        self._gesture_timer.timeout.connect(self._end_gesture)

    def _end_gesture(self):
        self._stepped = False

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Wheel:
            try:
                delta = int(event.angleDelta().y())
            except Exception:
                delta = 0
            if not delta:
                try:
                    delta = int(event.pixelDelta().y()) * 8   # 触控板像素级滚动
                except Exception:
                    delta = 0
            if delta:
                self._acc += delta
                # 一次滚轮事件与同一串连续事件合计最多换一天；高分辨率 240/360
                # 或驱动拆分出的多条事件都不能一次跳多天。
                if abs(self._acc) >= self._STEP_UNIT:
                    if not self._stepped:
                        # 向下滚(负) = 后一天，向上滚(正) = 前一天
                        forward = self._acc < 0
                        self._stepped = True
                        self.sig_step.emit(1 if forward else -1)
                        self._gesture_timer.start(self._GESTURE_GAP_MS)
                    self._acc = 0
            return True
        return super().eventFilter(obj, event)


class _QuoteWorker(SafeWorker):
    """后台取单只股票实时快照，避免网络阻塞主界面。"""

    sig_quote = pyqtSignal(object)

    def __init__(self, provider, code):
        super().__init__(None)
        self._provider = provider
        self._code = code

    def _run(self):
        quote = None
        try:
            quotes = self._provider.get_realtime_quotes([self._code])
            if isinstance(quotes, dict):
                quote = quotes.get(self._code)
        except Exception:
            quote = None
        self.sig_quote.emit(quote)


class _TodayMinuteWorker(SafeWorker):
    """后台拉取单只股票当日分钟线（1分/15分），避免网络阻塞主界面。"""

    sig_frames = pyqtSignal(int, object)

    def __init__(self, provider, code, date_str, seq):
        super().__init__(None)
        self._provider = provider
        self._code = code
        self._date_str = date_str
        self._seq = seq

    def _run(self):
        frames = {}
        getter = getattr(self._provider, "get_minute_kline", None)
        if callable(getter):
            for period in (1, 15):
                count = 240 if period == 1 else 16
                try:
                    df = getter(self._code, period, count, self._date_str)
                except Exception:
                    df = None
                if df is not None and len(df):
                    frames[period] = df
        self.sig_frames.emit(self._seq, frames)


class IntradayPanel(QWidget):
    """替换右下日志栏的行情面板；内部保存分钟页，切换不重复读取。"""

    sig_close = pyqtSignal()
    # 滚轮切日：+1 下一交易日、-1 上一交易日（主窗口负责找出相邻交易日并重载）
    sig_step_day = pyqtSignal(int)

    def __init__(self, code, name, date_str, minute_provider, rt_provider=None,
                 adjust_mode="qfq", baseline_close=None, price_scale=1.0,
                 parent=None, is_dark=True):
        super().__init__(parent)
        self._code = code
        self._name = name or ""
        self._date_str = date_str
        self._minute_provider = minute_provider
        self._rt_provider = rt_provider
        self._adjust_mode = adjust_mode
        self._baseline_close = baseline_close
        self._price_scale = float(price_scale) if price_scale else 1.0
        self._is_dark = is_dark
        self._minute_pages = {}
        self._quote_worker = None
        self._today_minute_worker = None
        self._minute_req_seq = 0
        self._snapshot_requested_date = ""
        self._today_frames = {}

        sup = getattr(self._rt_provider, "supports_realtime", None)
        self._rt_supported = bool(sup is not None and sup())

        self._build_ui()
        self._wheel_filter = _WheelStepFilter(self)
        self._wheel_filter.sig_step.connect(self.sig_step_day)
        self._time_share = TimeShareChart(
            code, name, date_str, minute_provider,
            adjust_mode=adjust_mode, baseline_close=baseline_close,
            price_scale=self._price_scale,
            parent=self, is_dark=is_dark)
        self._time_share.sig_snapshot.connect(self._update_snapshot)
        self._stack.addWidget(self._time_share)
        # 兼容旧调用方/测试通过面板直接读取分时提示文本。
        self._hint = self._time_share._hint

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(_REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self._request_realtime)

        self._minute_req_seq += 1
        self._start_today_minute_worker(self._minute_req_seq)
        self._show_page(MODE_TIME_SHARE, load=True)
        self._install_wheel_step()

    def _install_wheel_step(self):
        """给页内所有图形区装上「滚轮切日」过滤器（新页/切页后调用）。"""
        flt = getattr(self, "_wheel_filter", None)
        if flt is None:
            return
        from PyQt5.QtWidgets import QGraphicsView
        for view in self.findChildren(QGraphicsView):
            view.installEventFilter(flt)
            vp = view.viewport()
            if vp is not None:
                vp.installEventFilter(flt)

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        top = QHBoxLayout()
        top.setContentsMargins(8, 4, 8, 4)
        top.setSpacing(8)
        self._title = QLabel(self._title_text())
        self._mode_combo = QComboBox()
        self._mode_combo.addItems([MODE_TIME_SHARE, MODE_1M, MODE_15M])
        self._mode_combo.setCurrentText(MODE_TIME_SHARE)
        self._mode_combo.currentTextChanged.connect(self._on_mode_changed)
        self._snapshot = QLabel("—")
        self._close_btn = QPushButton("返回日志")
        self._close_btn.clicked.connect(self._emit_close)
        top.addWidget(self._title)
        top.addStretch()
        top.addWidget(QLabel("周期:"))
        top.addWidget(self._mode_combo)
        top.addWidget(self._snapshot)
        top.addWidget(self._close_btn)
        lay.addLayout(top)

        self._stack = QStackedWidget()
        lay.addWidget(self._stack, 1)

        disable_scroll_on_selectors(self)
        self._apply_header_style()

    def _title_text(self):
        return f"{self._name} {self._code} {self._date_str}"

    def _apply_header_style(self):
        if self._is_dark:
            fg, muted, bg, border = "#e6edf3", "#8b949e", "#21262d", "#30363d"
        else:
            fg, muted, bg, border = "#24292f", "#57606a", "#ffffff", "#d0d7de"
        self._title.setStyleSheet(
            f"color: {fg}; font-weight: bold; font-size: {fs(16)}px;")
        self._snapshot.setStyleSheet(
            f"color: {fg}; font-size: {fs(16)}px; font-weight: bold;")
        self._mode_combo.setStyleSheet(
            f"QComboBox {{ background: {bg}; color: {fg}; border: 1px solid {border};"
            f" border-radius: 3px; padding: 2px 8px; font-size: {fs(14)}px; }}")
        self._close_btn.setStyleSheet(
            f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {border};"
            f" border-radius: 3px; padding: 2px 10px; font-size: {fs(14)}px; }}"
            f"QPushButton:hover {{ border-color: {'#58a6ff' if self._is_dark else '#0969da'}; }}")

    def apply_theme(self, is_dark):
        self._is_dark = bool(is_dark)
        self._apply_header_style()
        if hasattr(self, "_time_share"):
            self._time_share.apply_theme(self._is_dark)
        for panel in self._minute_pages.values():
            panel.apply_theme(self._is_dark)

    def load_stock(self, code, name, date_str, minute_provider, adjust_mode="qfq",
                   baseline_close=None, price_scale=1.0, rt_provider=None):
        self._code = code
        self._name = name or ""
        self._date_str = date_str
        self._minute_provider = minute_provider
        self._adjust_mode = adjust_mode
        self._baseline_close = baseline_close
        self._price_scale = float(price_scale) if price_scale else 1.0
        if rt_provider is not None:
            self._rt_provider = rt_provider
            sup = getattr(self._rt_provider, "supports_realtime", None)
            self._rt_supported = bool(sup is not None and sup())
        self._minute_req_seq += 1
        self._snapshot_requested_date = ""
        self._today_frames = {}
        self._start_today_minute_worker(self._minute_req_seq)
        self._title.setText(self._title_text())
        self._snapshot.setText("—")
        self._time_share.load_stock(code, name, date_str, minute_provider,
                                    adjust_mode=adjust_mode,
                                    baseline_close=baseline_close,
                                    price_scale=self._price_scale)
        for panel in self._minute_pages.values():
            panel.load_stock(code, name, date_str, minute_provider,
                             adjust_mode=adjust_mode,
                             baseline_close=baseline_close,
                             price_scale=self._price_scale)
        self._show_page(self._mode_combo.currentText(), load=True)

    def _start_today_minute_worker(self, seq):
        if (not self._rt_supported or self._rt_provider is None
                or not self._is_today_trade_day()):
            return
        if not callable(getattr(self._rt_provider, "get_minute_kline", None)):
            return
        worker = self._today_minute_worker
        if worker is not None and worker.isRunning():
            return
        worker = _TodayMinuteWorker(self._rt_provider, self._code,
                                    self._date_str, seq)
        worker.sig_frames.connect(self._on_today_minute_frames)
        worker.sig_error.connect(lambda _msg: None)
        worker.finished.connect(self._on_today_minute_finished)
        self._today_minute_worker = worker
        worker.start()

    def _on_today_minute_frames(self, seq, frames):
        if seq != self._minute_req_seq:
            return
        self._today_frames = dict(frames or {})
        one = frames.get(1)
        if one is not None:
            self._time_share.set_external_minute(one)
        for period, panel in self._minute_pages.items():
            if period in frames:
                panel.set_external_minute(period, frames[period])

    def _on_today_minute_finished(self):
        worker = self.sender()
        finished_seq = getattr(worker, "_seq", None)
        if worker is self._today_minute_worker:
            worker.deleteLater()
            self._today_minute_worker = None
        new_worker_started = False
        if finished_seq != self._minute_req_seq:
            self._start_today_minute_worker(self._minute_req_seq)
            new_worker_started = (self._today_minute_worker is not None
                                  and self._today_minute_worker.isRunning())
        if self._is_today_trade_day() and not new_worker_started:
            self._request_realtime(force=True)

    def _on_mode_changed(self, mode):
        self._show_page(mode)

    def _show_page(self, mode, load=False):
        if mode == MODE_TIME_SHARE:
            if load:
                self._time_share.load_stock(
                    self._code, self._name, self._date_str,
                    self._minute_provider, adjust_mode=self._adjust_mode,
                    baseline_close=self._baseline_close,
                    price_scale=self._price_scale)
            if 1 in self._today_frames:
                self._time_share.set_external_minute(self._today_frames[1])
            self._stack.setCurrentWidget(self._time_share)
            self._update_timer_state()
            if self._can_refresh():
                worker = self._today_minute_worker
                if worker is None or not worker.isRunning():
                    self._request_realtime()
            elif self._can_snapshot_once():
                worker = self._today_minute_worker
                if worker is None or not worker.isRunning():
                    self._request_realtime(force=True)
            return

        period = 1 if mode == MODE_1M else 15
        panel = self._ensure_minute_page(period)
        if load:
            panel.load_stock(self._code, self._name, self._date_str,
                             self._minute_provider, adjust_mode=self._adjust_mode,
                             baseline_close=self._baseline_close)
        if period in self._today_frames:
            panel.set_external_minute(period, self._today_frames[period])
        self._stack.setCurrentWidget(panel)
        self._stop_timer()
        self._install_wheel_step()      # 新建的 1 分/15 分页也要能滚轮切日

    def _ensure_minute_page(self, period):
        panel = self._minute_pages.get(period)
        if panel is not None:
            return panel
        panel = MinuteKlinePanel(
            self._code, self._name, self._date_str, self._minute_provider,
            adjust_mode=self._adjust_mode, baseline_close=self._baseline_close,
            price_scale=self._price_scale,
            parent=self, embedded=True, is_dark=self._is_dark)
        if period == 15:
            panel.set_period(15)
        self._minute_pages[period] = panel
        self._stack.addWidget(panel)
        return panel

    def _is_today_trade_day(self):
        now = datetime.now()
        return self._date_str == now.strftime("%Y%m%d") and is_trade_day(now)

    def _can_refresh(self):
        if not self._rt_supported or self._rt_provider is None:
            return False
        now = datetime.now()
        if not self._is_today_trade_day():
            return False
        hm = now.strftime("%H:%M")
        return ("09:30" <= hm <= "11:30") or ("13:00" <= hm <= "15:00")

    def _can_snapshot_once(self):
        """当日非连续竞价时段（午休/收盘后）允许拉取一次快照作为兜底展示。"""
        if not self._rt_supported or self._rt_provider is None:
            return False
        if not self._is_today_trade_day():
            return False
        return self._snapshot_requested_date != self._date_str

    def _update_timer_state(self):
        if self._can_refresh() and self._mode_combo.currentText() == MODE_TIME_SHARE:
            if not self._refresh_timer.isActive():
                self._refresh_timer.start()
        else:
            self._refresh_timer.stop()

    def _request_realtime(self, force=False):
        if self._rt_provider is None or self._rt_supported is False:
            return
        if not force and not self._can_refresh():
            return
        if force and not self._is_today_trade_day():
            return
        worker = self._quote_worker
        if worker is not None and worker.isRunning():
            return
        worker = _QuoteWorker(self._rt_provider, self._code)
        worker.sig_quote.connect(self._on_quote)
        worker.sig_error.connect(lambda _msg: None)
        worker.finished.connect(self._on_worker_finished)
        self._quote_worker = worker
        self._snapshot_requested_date = self._date_str
        worker.start()

    def _on_quote(self, quote):
        if not quote:
            return
        if hasattr(self, "_time_share"):
            self._time_share.apply_realtime(quote)

    def _on_worker_finished(self):
        worker = self.sender()
        if worker is self._quote_worker:
            worker.deleteLater()
            self._quote_worker = None

    def _update_snapshot(self, price, pct):
        if self._is_dark:
            color = "#f85149" if pct > 0 else "#3fb950" if pct < 0 else "#8b949e"
        else:
            color = "#cf222e" if pct > 0 else "#1a7f37" if pct < 0 else "#57606a"
        self._snapshot.setText(f"{price:.2f}  {pct:+.2f}%")
        self._snapshot.setStyleSheet(
            f"color: {color}; font-size: {fs(16)}px; font-weight: bold;")

    def _stop_timer(self):
        self._refresh_timer.stop()

    def stop(self):
        self._stop_timer()
        worker = self._quote_worker
        if worker is not None and worker.isRunning():
            worker.wait(1500)

    def _emit_close(self):
        self.stop()
        self.sig_close.emit()

    def closeEvent(self, event):
        self.stop()
        super().closeEvent(event)
