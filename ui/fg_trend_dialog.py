# -*- coding: utf-8 -*-
"""贪恐指数趋势折线图对话框。独立于主窗口，通过 log_cb 回调输出日志。"""
import threading
from datetime import datetime as _dt, timedelta
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QDateEdit,
)
from PyQt5.QtCore import QDate, pyqtSignal
from ui.safe_worker import SafeWorker
from ui.utils import disable_scroll_on_selectors
import pyqtgraph as pg


class FGHistoryWorker(SafeWorker):
    """在后台用本地日线补建贪恐指数历史。"""

    sig_log = pyqtSignal(str)

    def __init__(self, engine, start_date, end_date, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.start_date = start_date
        self.end_date = end_date
        self._stop_event = threading.Event()

    def request_stop(self):
        self._stop_event.set()

    def _run(self):
        try:
            count = self.engine.build_history(
                self.start_date,
                self.end_date,
                progress_cb=None,
                cancel_event=self._stop_event,
                quiet=True,
            )
            if self._stop_event.is_set():
                self.sig_log.emit(f"补建已停止，本次新增 {count} 天")
            else:
                self.sig_log.emit(f"补建历史完成，新增 {count} 天")
        except Exception as e:
            self.sig_log.emit(f"补建历史失败: {e}")


class FGTrendDialog(QDialog):
    """Fear & Greed 指数历史趋势折线图。

    Usage:
        dlg = FGTrendDialog(history, parent=self, log_cb=self._log)
        dlg.exec_()
    """

    def __init__(self, history: list, engine=None, parent=None, log_cb=None):
        super().__init__(parent)
        self.history = history
        self.engine = engine
        self._log_cb = log_cb
        self._build_worker = None
        self.setWindowTitle("贪恐指数趋势")
        self.resize(800, 500)
        self._init_ui()
        disable_scroll_on_selectors(self)

    def _init_ui(self):
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self._range_combo = QComboBox()
        self._range_combo.addItems(["1个月", "6个月", "自定义"])
        top.addWidget(QLabel("范围:"))
        top.addWidget(self._range_combo)
        # _start_edit/_end_edit created BEFORE signal connection to avoid AttributeError
        self._start_edit = QDateEdit()
        self._start_edit.setCalendarPopup(True)
        self._start_edit.setVisible(False)
        self._start_edit.setDisplayFormat("yyyy-MM-dd")
        top.addWidget(QLabel("从:"))
        top.addWidget(self._start_edit)
        self._end_edit = QDateEdit()
        self._end_edit.setCalendarPopup(True)
        self._end_edit.setVisible(False)
        self._end_edit.setDisplayFormat("yyyy-MM-dd")
        self._end_edit.setDate(QDate.currentDate())
        top.addWidget(QLabel("至:"))
        top.addWidget(self._end_edit)
        btn_apply = QPushButton("应用")
        btn_apply.clicked.connect(self._on_apply)
        top.addWidget(btn_apply)
        self._build_btn = QPushButton("补建历史")
        self._build_btn.setEnabled(self.engine is not None)
        self._build_btn.clicked.connect(self._on_build_history)
        top.addWidget(self._build_btn)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop_build)
        top.addWidget(self._stop_btn)
        top.addStretch()
        lay.addLayout(top)
        self._plot_widget = pg.PlotWidget()
        self._plot_widget.setBackground("#0d1117")
        self._plot_widget.showGrid(x=True, y=True, alpha=0.3)
        self._plot_widget.setLabel("left", "指数")
        self._plot_widget.setYRange(0, 100)
        lay.addWidget(self._plot_widget, 1)
        # Block signals during init, then connect and manually trigger initial plot
        self._range_combo.blockSignals(True)
        self._range_combo.setCurrentIndex(1)
        self._range_combo.blockSignals(False)
        self._range_combo.currentTextChanged.connect(self._on_range_changed)
        self._on_range_changed("6个月")

    def _log(self, msg):
        """优先使用 log_cb，fallback 到 parent._log。"""
        if self._log_cb:
            try:
                self._log_cb(f"[FearGreed] {msg}")
                return
            except Exception:
                pass
        p = self.parent()
        if p and hasattr(p, "_log"):
            p._log(f"[FearGreed] {msg}")

    def _on_range_changed(self, text):
        is_custom = text == "自定义"
        if hasattr(self, "_start_edit"):
            self._start_edit.setVisible(is_custom)
        if hasattr(self, "_end_edit"):
            self._end_edit.setVisible(is_custom)
        if not is_custom:
            self._log(f"范围: {text}")
            self._plot(text.lower().replace(" ", ""))
        else:
            self._plot_widget.clear()

    def _on_apply(self):
        if not hasattr(self, "_start_edit") or not hasattr(self, "_end_edit"):
            return
        s = self._start_edit.date().toString("yyyyMMdd")
        e = self._end_edit.date().toString("yyyyMMdd")
        self._plot_custom(s, e)

    def _current_build_range(self):
        text = self._range_combo.currentText()
        today = _dt.now()
        if text == "自定义":
            start = self._start_edit.date().toString("yyyyMMdd")
            end = self._end_edit.date().toString("yyyyMMdd")
            return start, end
        days = 30 if text == "1个月" else 180
        start = (today - timedelta(days=days)).strftime("%Y%m%d")
        end = today.strftime("%Y%m%d")
        return start, end

    def _on_build_history(self):
        owner = self.parent()
        worker = getattr(owner, "_fg_build_worker", None)
        if not self.engine or (worker is not None and worker.isRunning()):
            return
        start, end = self._current_build_range()
        if start > end:
            self._log("起始日期晚于结束日期，请检查范围")
            return
        if not hasattr(owner, "start_fg_history_build"):
            self._log("无法启动后台补建任务")
            return
        owner.start_fg_history_build(start, end, done_cb=self._on_build_finished)
        self._build_btn.setEnabled(False)
        self._build_btn.setText("补建中...")
        self._stop_btn.setEnabled(True)

    def _on_stop_build(self):
        owner = self.parent()
        if hasattr(owner, "stop_fg_history_build"):
            owner.stop_fg_history_build()
            self._log("已请求停止补建")

    def _on_build_finished(self):
        self._build_btn.setEnabled(True)
        self._build_btn.setText("补建历史")
        self._stop_btn.setEnabled(False)
        if self.engine:
            self.history = self.engine.load_history()
        text = self._range_combo.currentText()
        if text == "自定义":
            self._on_apply()
        else:
            self._on_range_changed(text)

    def closeEvent(self, event):
        super().closeEvent(event)

    def _plot(self, period):
        days = 30 if period == "1个月" else 180
        cutoff = (_dt.now() - timedelta(days=days)).strftime("%Y%m%d")
        filtered = [h for h in self.history if h["date"] >= cutoff]
        if not filtered and self.history:
            filtered = self.history
            self._log(f"{period}: {cutoff} 之后暂无数据，显示全部 {len(filtered)} 点")
        else:
            span = ""
            if filtered:
                span = f"，区间 {filtered[0]['date']}~{filtered[-1]['date']}"
            self._log(f"{period}: 截止 {cutoff}，显示 {len(filtered)}/{len(self.history)} 个交易日{span}")
        self._draw_chart(filtered)

    def _plot_custom(self, start, end):
        filtered = [h for h in self.history if start <= h["date"] <= end]
        span = ""
        if filtered:
            span = f"，区间 {filtered[0]['date']}~{filtered[-1]['date']}"
        self._log(f"自定义 {start}-{end}: 显示 {len(filtered)}/{len(self.history)} 个交易日{span}")
        self._draw_chart(filtered)

    def _draw_chart(self, data):
        self._plot_widget.clear()
        if not data:
            no_data = pg.TextItem("暂无数据", anchor=(0.5, 0.5), color=(150, 150, 150))
            self._plot_widget.addItem(no_data)
            no_data.setPos(0, 50)
            return
        x_vals = list(range(len(data)))
        y_vals = [d["value"] for d in data]
        labels = [d["date"] for d in data]
        brush_green = pg.mkBrush(25, 200, 50, 40)
        brush_yellow = pg.mkBrush(200, 180, 50, 40)
        brush_orange = pg.mkBrush(200, 140, 50, 40)
        brush_red = pg.mkBrush(200, 50, 50, 40)
        no_pen = pg.mkPen(None)
        self._plot_widget.addItem(pg.LinearRegionItem([0, 25], orientation="horizontal", brush=brush_green, pen=no_pen))
        self._plot_widget.addItem(pg.LinearRegionItem([25, 45], orientation="horizontal", brush=brush_yellow, pen=no_pen))
        self._plot_widget.addItem(pg.LinearRegionItem([55, 75], orientation="horizontal", brush=brush_orange, pen=no_pen))
        self._plot_widget.addItem(pg.LinearRegionItem([75, 100], orientation="horizontal", brush=brush_red, pen=no_pen))
        line_pen = pg.mkPen(color=(88, 166, 255), width=3)
        self._plot_widget.plot(x_vals, y_vals, pen=line_pen, symbol="o", symbolSize=6, symbolBrush=(88, 166, 255), symbolPen="w")
        ticks = []
        step = max(1, len(labels) // 12)
        for idx in range(0, len(labels), step):
            ticks.append((float(idx), labels[idx][4:]))
        self._plot_widget.getAxis("bottom").setTicks([ticks])
        if y_vals:
            t = pg.TextItem(f"{y_vals[-1]:.1f}", anchor=(0, 1))
            t.setPos(len(x_vals)-1, y_vals[-1])
            self._plot_widget.addItem(t)
        # Show date range on the chart
        date_range = f"{labels[0]} ~ {labels[-1]}  ({len(data)} 个交易日)"
        title = pg.TextItem(date_range, anchor=(0, 0), color=(200, 200, 200))
        title.setPos(0, 98)
        self._plot_widget.addItem(title)
