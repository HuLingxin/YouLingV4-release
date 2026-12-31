# -*- coding: utf-8 -*-
"""成交排行视图（嵌入主窗口中栏）。

- 周期：日=最近1 / 周=5 / 月=20 / 年=250 个交易日（滚动窗口），可自选截止日。
- 成交额列 = 窗口累计；涨跌幅列 = 窗口最后交易日单日涨跌；区间涨跌幅列 = 窗口首尾累计。
- 涨跌幅列涨红跌绿；日榜盘中实时（QMT/Mootdx），其余/非交易时段走本地日线。
- emit sig_open_stock(code, name) 由主窗口接 K 线跳转。
"""
import json
import time

from datetime import datetime

from PyQt5.QtCore import Qt, QTimer, QSettings, QDate, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QTableWidget, QTableWidgetItem,
    QPushButton, QRadioButton, QDateEdit, QHeaderView, QAbstractItemView, QFrame,
    QMenu,
)

from engine.turnover_ranking import is_trading_session, PERIOD_SESSIONS
from engine.app_settings import INI_FORMAT, INI_PATH
from ui.settings_schema import get_setting
from ui.nav_table import _NavTable, finish_table_fill

MARKET_HEADERS = ["排名", "代码", "名称", "现价", "涨跌幅%", "区间成交额(亿)",
                  "区间涨跌幅%", "行业"]
INDUSTRY_HEADERS = ["排名", "行业", "区间成交额(亿)", "涨跌幅%", "区间涨跌幅%", "股票数"]
PERIOD_LABELS = [("日", "day"), ("周", "week"), ("月", "month"), ("年", "year")]

# 基准列宽(100%字号)：按中栏实际宽度等比缩放，避免行业/名称等单列被拉得过宽
MARKET_BASE_WIDTHS = [44, 76, 120, 70, 80, 128, 108, 190]
INDUSTRY_BASE_WIDTHS = [46, 250, 148, 96, 128, 92]


def _fmt_amount(v):
    try:
        return "%.2f" % (float(v or 0) / 1e8)
    except Exception:
        return "-"


def _fmt_num(v, signed=False):
    try:
        return ("%+.2f" if signed else "%.2f") % float(v)
    except Exception:
        return "-"


class TurnoverView(QWidget):
    """中栏成交排行视图。"""

    sig_open_stock = pyqtSignal(str, str)
    sig_toggle_watchlist = pyqtSignal(str, str)

    # 单轮刷新超过它就算「慢机」：一轮要读全市场日线（5000+ 个文件），
    # 机械盘/带杀软实时扫描的机器上可能要几十秒，自动间隔翻倍避免把磁盘占满。
    SLOW_REFRESH_S = 5.0

    def __init__(self, parent=None, tdx_path: str = "", top_n: int = 10,
                 busy_check=None):
        super().__init__(parent)
        self._tdx_path = tdx_path or ""
        self._top_n = top_n
        # 返回 True 表示有重任务在跑（下载/扫描/预筛选/分析/修复）：自动刷新让路，
        # 否则慢机上「排行走吧 + 下载」会互相抢磁盘，界面整体变卡。
        self._busy_check = busy_check
        self._refresh_started = 0.0
        self._last_refresh_s = 0.0
        self._settings = QSettings(INI_PATH, INI_FORMAT)
        is_dark = str(get_setting(self._settings, "theme")) == "深色"
        self._up_color = QColor("#ff6b6b" if is_dark else "#c62828")
        self._down_color = QColor("#69db7c" if is_dark else "#1b5e20")
        self._flat_color = QColor(200, 200, 200) if is_dark else QColor(120, 120, 120)
        self._dark = is_dark

        self._worker = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_auto_tick)
        self._auto_ms = 30_000
        self._mode = "market"          # market | industry | industry_stocks
        self._industry_filter = ""
        self._period = "day"
        self._cutoff = datetime.now().strftime("%Y%m%d")
        self._payload = None
        self._local = None
        self._source = None
        self._industry_store = None
        self._watch_codes = set()

        self._col_width_timer = QTimer(self)
        self._col_width_timer.setSingleShot(True)
        self._col_width_timer.setInterval(400)
        self._col_width_timer.timeout.connect(self._save_col_widths)
        self._build_ui()
        self._restore_saved_col_bases()

    # ---- UI ----
    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        # 第一行：模式(个股榜/行业榜/返回) + 周期(日/周/月/年)，降低单行最小宽度
        row1 = QHBoxLayout()
        row1.setSpacing(6)
        self._rb_market = QRadioButton("个股榜")
        self._rb_market.setChecked(True)
        self._rb_industry = QRadioButton("行业榜")
        self._rb_market.toggled.connect(lambda _c: self._on_mode_changed())
        self._rb_industry.toggled.connect(lambda _c: self._on_mode_changed())
        row1.addWidget(self._rb_market)
        row1.addWidget(self._rb_industry)

        self._btn_back = QPushButton("← 返回全市场")
        self._btn_back.setVisible(False)
        self._btn_back.clicked.connect(self._back_to_market)
        row1.addWidget(self._btn_back)

        # 周期切换
        self._period_btns = {}
        for label, key in PERIOD_LABELS:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setAutoExclusive(True)
            b.setChecked(key == "day")
            b.clicked.connect(lambda _c, k=key: self._on_period_changed(k))
            self._period_btns[key] = b
            row1.addWidget(b)
        row1.addStretch(1)
        lay.addLayout(row1)

        # 第二行：截止日 + 数据源/刷新
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel("截止日"))
        self._date_edit = QDateEdit()
        self._date_edit.setCalendarPopup(True)
        self._date_edit.setDisplayFormat("yyyy-MM-dd")
        self._date_edit.setDate(QDate.currentDate())
        self._date_edit.dateChanged.connect(self._on_cutoff_changed)
        row2.addWidget(self._date_edit)
        row2.addStretch(1)
        self._lbl_source = QLabel("数据源：--")
        row2.addWidget(self._lbl_source)
        self._lbl_updated = QLabel("")
        row2.addWidget(self._lbl_updated)
        self._btn_refresh = QPushButton("刷新")
        self._btn_refresh.clicked.connect(self.refresh)
        row2.addWidget(self._btn_refresh)
        lay.addLayout(row2)

        self._table = _NavTable()
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setVisible(False)
        self._table.itemDoubleClicked.connect(self._on_double)
        # 滚轮只滚动列表；Ctrl+滚轮逐只换股/换行业；回车/→ 打开
        self._table.navActivated.connect(self._on_nav_activated)
        self._table.navPreview.connect(self._on_nav_activated)
        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Interactive)
        hh.setDefaultAlignment(Qt.AlignCenter)
        hh.setMinimumSectionSize(44)
        hh.sectionResized.connect(self._on_section_resized)
        self._programmatic_column_resize = False
        self._col_bases = {}
        self._layout_by_key = {}
        self._layout_pending = False
        self._table.setStyleSheet(
            "QTableWidget { gridline-color: #30363d; }"
            "QTableWidget::item { text-align: center; }")
        self._table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._on_context_menu)
        lay.addWidget(self._table, 1)

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        lay.addWidget(line)
        self._lbl_status = QLabel(
            "日=最近1个交易日 · 周=最近5个 · 月=20个 · 年=250个；"
            "涨跌幅=窗口最后交易日单日，区间涨跌幅=窗口首尾累计；双击股票看K线。")
        lay.addWidget(self._lbl_status)

    # ---- 过滤项变化 ----
    def _on_period_changed(self, key):
        if key == self._period:
            return
        self._period = key
        self._invalidate_and_refresh()

    def _on_cutoff_changed(self, _date):
        cutoff = self._date_edit.date().toString("yyyyMMdd")
        if cutoff == self._cutoff:
            return
        self._cutoff = cutoff
        self._invalidate_and_refresh()

    def _invalidate_and_refresh(self):
        self._payload = None
        self._render()
        self.refresh()

    def _on_mode_changed(self):
        if self._rb_industry.isEnabled() and self._rb_industry.isChecked():
            self._mode = "industry"
            self._industry_filter = ""
            self._btn_back.setVisible(False)
        elif self._rb_market.isChecked():
            self._mode = "market"
            self._industry_filter = ""
            self._btn_back.setVisible(False)
        self._render()

    def _back_to_market(self):
        self._rb_market.setChecked(True)
        self._on_mode_changed()

    def _enter_industry(self, name):
        self._industry_filter = name
        self._mode = "industry_stocks"
        self._btn_back.setVisible(True)
        self._render()

    # ---- 数据 ----
    def is_empty(self) -> bool:
        return not self._payload or not (self._payload.get("market")
                                         or self._payload.get("industries"))

    def refresh(self):
        if self._worker is not None:
            return
        self._ensure_deps()
        from ui.turnover_worker import TurnoverWorker
        self._refresh_started = time.monotonic()
        self._btn_refresh.setEnabled(False)
        self._set_status("刷新中…", ok=True)
        self._worker = TurnoverWorker(self._local, self._source,
                                      self._industry_store, period=self._period,
                                      cutoff=self._cutoff, top_n=self._top_n)
        self._worker.sig_result.connect(self._on_result)
        self._worker.sig_error.connect(self._on_error)
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()

    def _ensure_deps(self):
        if self._local is None:
            from data.tdx_provider import TdxProvider
            from engine.turnover_source import TurnoverSource, IndustryStore
            self._local = TdxProvider(self._tdx_path)
            self._source = TurnoverSource(self._tdx_path)
            self._industry_store = IndustryStore()

    def _on_worker_finished(self):
        w = self._worker
        self._worker = None
        self._btn_refresh.setEnabled(True)
        if w is not None:
            w.deleteLater()

    def _on_result(self, payload):
        self._payload = payload
        src = str(payload.get("source", "日线"))
        self._lbl_source.setText(f"数据源：{src}")
        n = PERIOD_SESSIONS.get(payload.get("period", self._period), 1)
        self._lbl_updated.setText(f"最近{n}个交易日·截止 {payload.get('cutoff', '')} · "
                                  f"{payload.get('stock_count', 0)} 只")
        industry_ok = bool(payload.get("industry_ok"))
        if not industry_ok and self._mode == "industry":
            self._mode = "market"
        self._rb_industry.setEnabled(industry_ok)
        tip = "" if industry_ok else "行业缓存不可用（随包缓存缺失）"
        self._rb_industry.setToolTip(tip)
        self._set_status("刷新完成", ok=True)
        self._render()
        self._schedule_auto(payload)

    def _on_error(self, msg):
        self._set_status(f"刷新失败：{msg}", ok=False)
        self._schedule_auto(self._payload)

    def _schedule_auto(self, payload):
        self._timer.stop()
        if self._refresh_started:
            self._last_refresh_s = time.monotonic() - self._refresh_started
            self._refresh_started = 0.0
        if payload is None:
            return
        live = bool(payload.get("live"))
        if not live:
            return
        if not (self.isVisible() and is_trading_session(datetime.now())):
            return
        src = str(payload.get("source", ""))
        interval = 30_000 if src == "QMT" else 120_000
        if self._last_refresh_s >= self.SLOW_REFRESH_S:
            # 慢机：单轮扫描久，拉长间隔，别让后台一遍接一遍地扫全市场
            interval *= 2
        self._timer.start(interval)

    def _on_auto_tick(self):
        if not (self.isVisible() and is_trading_session(datetime.now())):
            return
        if self._busy_check is not None:
            try:
                if self._busy_check():
                    # 有重任务在跑：这一轮让路，60s 后再看（不影响手动「刷新」）
                    self._timer.start(60_000)
                    return
            except Exception:
                pass
        self.refresh()

    # ---- 渲染 ----
    def _render(self):
        table = self._table
        payload = self._payload
        table.blockSignals(True)
        table.setSortingEnabled(False)        # 填充期间不能被表头排序打乱
        try:
            headers, rows = [], []
            is_industry = False
            if not payload:
                headers, rows = MARKET_HEADERS, []
            elif self._mode == "industry" and payload.get("industry_ok"):
                headers, rows = INDUSTRY_HEADERS, payload.get("industries", [])
                is_industry = True
            elif self._mode == "industry_stocks":
                headers, rows = (MARKET_HEADERS,
                                 (payload.get("industry_stocks") or {})
                                 .get(self._industry_filter, []))
            else:
                headers, rows = MARKET_HEADERS, payload.get("market", [])

            table.setColumnCount(len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                if is_industry:
                    vals = [r.get("rank", ""), r.get("industry", ""),
                            _fmt_amount(r.get("amount")), _fmt_num(r.get("pct"), signed=True),
                            _fmt_num(r.get("pct_range"), signed=True), r.get("count", "")]
                    self._fill_row(table, i, vals, pct_cols={3, 4})
                else:
                    vals = [r.get("rank", ""), r.get("code", ""), r.get("name", ""),
                            _fmt_num(r.get("price")), _fmt_num(r.get("pct"), signed=True),
                            _fmt_amount(r.get("amount")),
                            _fmt_num(r.get("pct_range"), signed=True), r.get("industry", "")]
                    self._fill_row(table, i, vals, pct_cols={4, 6})
            self._relayout_columns()
            finish_table_fill(table)          # 数值列按真值排 + 表头点击排序
        finally:
            table.blockSignals(False)

    def _fill_row(self, table, i, vals, left_cols=(), pct_cols=()):
        for j, text in enumerate(vals):
            item = QTableWidgetItem(str(text if text is not None else "-"))
            item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter if j in left_cols
                                  else Qt.AlignCenter)
            if j in pct_cols:
                try:
                    v = float(text)
                    item.setForeground(self._up_color if v > 0 else
                                       self._down_color if v < 0 else self._flat_color)
                except Exception:
                    pass
            table.setItem(i, j, item)

    # ---- 列宽：随中栏实际宽度等比缩放，避免行业/名称等单列被拉得过宽 ----
    def _relayout_columns(self):
        self._layout_pending = False
        table = self._table
        n = table.columnCount()
        if n <= 0:
            return
        key = "industry" if n == len(INDUSTRY_HEADERS) else "market"
        base = self._col_bases.get(key)
        if base is None or len(base) != n:
            base = list(MARKET_BASE_WIDTHS if key == "market" else INDUSTRY_BASE_WIDTHS)
            self._col_bases[key] = base
        avail = table.viewport().width()
        if avail <= 0:
            return
        last = self._layout_by_key.get(key, -1)
        if last >= 0 and abs(avail - last) < 12:
            return
        hh = table.horizontalHeader()
        minsect = max(40, hh.minimumSectionSize())
        total = sum(base)
        scale = avail / float(total)
        widths = [max(minsect, int(round(b * scale))) for b in base]
        used = sum(widths[:-1])
        if avail - used >= minsect:
            widths[-1] = avail - used
        self._layout_by_key[key] = avail
        self._programmatic_column_resize = True
        try:
            for c, wd in enumerate(widths):
                table.setColumnWidth(c, wd)
        finally:
            self._programmatic_column_resize = False

    def _on_section_resized(self, _index, _old, _new):
        """用户手动拖动列宽后，以当前列宽为新基准，避免刷新/缩放时被打回。"""
        if self._programmatic_column_resize:
            return
        n = self._table.columnCount()
        if n <= 0:
            return
        key = "industry" if n == len(INDUSTRY_HEADERS) else "market"
        self._col_bases[key] = [self._table.columnWidth(c) for c in range(n)]
        self._col_width_timer.start()

    def _save_col_widths(self):
        """把用户拖出的实际列宽存盘，重启后继续生效。"""
        try:
            n = self._table.columnCount()
            if n <= 0:
                return
            key = "industry" if n == len(INDUSTRY_HEADERS) else "market"
            widths = [self._table.columnWidth(c) for c in range(n)]
            self._settings.setValue("turnover_col_" + key,
                                    json.dumps(widths))
        except Exception:
            pass

    def _restore_saved_col_bases(self):
        """恢复上次保存的列宽基准；无存档或列数不符时保留默认基准。"""
        fallbacks = {"market": MARKET_BASE_WIDTHS,
                     "industry": INDUSTRY_BASE_WIDTHS}
        try:
            for key, fallback in fallbacks.items():
                raw = self._settings.value("turnover_col_" + key, "")
                arr = json.loads(str(raw)) if raw else None
                if (isinstance(arr, list) and len(arr) == len(fallback)
                        and all(isinstance(x, (int, float)) for x in arr)):
                    self._col_bases[key] = [int(x) for x in arr]
        except Exception:
            pass

    def closeEvent(self, event):
        self._col_width_timer.stop()
        self._save_col_widths()
        super().closeEvent(event)

    def resizeEvent(self, event):
        """中栏宽度变化时，延后一帧等比重排列宽。"""
        super().resizeEvent(event)
        if not hasattr(self, "_layout_by_key"):
            return
        n = self._table.columnCount()
        if n <= 0:
            return
        key = "industry" if n == len(INDUSTRY_HEADERS) else "market"
        last = self._layout_by_key.get(key, -1)
        if last < 0 or abs(self._table.viewport().width() - last) < 12:
            return
        if not self._layout_pending:
            self._layout_pending = True
            QTimer.singleShot(0, self._relayout_columns)

    def _on_double(self, item):
        self._open_row(item.row())

    def _on_nav_activated(self, _table, row):
        """Ctrl+滚轮换选中 / 回车：与双击同样打开（个股看 K 线、行业进下钻）。"""
        self._open_row(row)

    def _open_row(self, row: int):
        """按当前模式打开一行：行业模式进入行业个股，个股模式发射看 K 线信号。"""
        table = self._table
        if row < 0 or row >= table.rowCount():
            return
        if self._mode == "industry":
            name_item = table.item(row, 1)
            if name_item:
                self._enter_industry(name_item.text())
            return
        code_item = table.item(row, 1)
        name_item = table.item(row, 2)
        if code_item and name_item:
            self.sig_open_stock.emit(code_item.text(), name_item.text())

    # ---- 右键：加入/删除自选（个股行；行业聚合行不弹菜单） ----
    def set_watch_codes(self, codes):
        self._watch_codes = set(codes or ())

    def _stock_row_at(self, pos):
        """返回右键命中的 (code, name)；行业聚合行/空白处返回 None。"""
        if self._mode == "industry":
            return None
        row = self._table.rowAt(pos.y())
        if row < 0:
            return None
        code_item = self._table.item(row, 1)
        name_item = self._table.item(row, 2)
        if code_item is None or name_item is None:
            return None
        code = code_item.text().strip()
        name = name_item.text().strip()
        if len(code) != 6 or not code.isdigit():
            return None
        return code, name

    def _watch_action_label(self, code, name):
        return (("删除自选" if code in self._watch_codes else "加入自选")
                + f" [{name}]")

    def _on_context_menu(self, pos):
        stock = self._stock_row_at(pos)
        if stock is None:
            return
        code, name = stock
        menu = QMenu(self._table)
        act = menu.addAction(self._watch_action_label(code, name))
        if menu.exec_(self._table.mapToGlobal(pos)) is act:
            self._emit_toggle_watchlist(code, name)

    def _emit_toggle_watchlist(self, code, name):
        """菜单选中后发信号（独立方法便于单测）。"""
        self.sig_toggle_watchlist.emit(code, name)

    def _set_status(self, text, ok=True):
        color = "#81c784" if self._dark else "#2e7d32"
        if not ok:
            color = "#ff6b6b" if self._dark else "#c62828"
        self._lbl_status.setText(text)
        self._lbl_status.setStyleSheet(f"color:{color};")
