# -*- coding: utf-8 -*-
"""每日推送面板：单日 / 本月明细 / 本月汇总。"""
import os
import threading
from datetime import datetime, timedelta

from PyQt5.QtCore import Qt, QDate, pyqtSignal
from PyQt5.QtWidgets import (QCheckBox, QComboBox, QDateEdit, QHBoxLayout,
                             QLabel, QPushButton, QSpinBox, QTableWidget,
                             QTableWidgetItem, QVBoxLayout, QWidget)

from domain.calendar import is_trade_day
from domain.stock import Signal
from engine import daily_push
from ui.nav_table import _NavTable, finish_table_fill
from ui.safe_worker import SafeWorker
from ui.utils import disable_selector_wheel, scaled_size
from ui.settings_schema import get_setting


class _BackfillWorker(SafeWorker):
    """用收盘数据补跑缺失日期的每日推送（只归档，不发送）。"""
    sig_progress = pyqtSignal(int, int)
    sig_status = pyqtSignal(str)
    sig_done = pyqtSignal()

    def __init__(self, scanner, provider, base_dir, strategies, strategy_map,
                 dates, prefixes, exclude_st, exclude_xst, on_log=None, parent=None):
        super().__init__(parent)
        self.scanner = scanner
        self.provider = provider
        self.base_dir = base_dir
        self.strategies = list(strategies)
        self.strategy_map = dict(strategy_map or {})
        self.dates = list(dates)
        self.prefixes = prefixes
        self.exclude_st = exclude_st
        self.exclude_xst = exclude_xst
        self.on_log = on_log or (lambda _m: None)
        self.cancel_event = threading.Event()
        self._total = max(1, len(self.dates) * max(1, len(self.strategies)))

    def abort(self):
        self.cancel_event.set()

    def _run(self):
        total = self._total
        done = 0
        latest = str(self.provider.get_latest_date() or "")
        for ds in self.dates:
            if self.cancel_event.is_set():
                self.sig_status.emit("已取消")
                return
            for sname in self.strategies:
                if self.cancel_event.is_set():
                    self.sig_status.emit("已取消")
                    return
                done += 1
                self.sig_progress.emit(done, total)
                if daily_push.has_push_day(self.base_dir, sname, ds):
                    continue
                if latest and ds > latest:
                    continue
                records = daily_push.load_analysis_records(
                    self.base_dir, sname, ds)
                if not records:
                    strat = self.strategy_map.get(sname)
                    if strat is None:
                        continue
                    try:
                        signals = self.scanner.run(
                            target_date=ds, strategy=strat,
                            check_bottom=True, prefixes=self.prefixes,
                            with_realtime=False,
                            exclude_st=self.exclude_st,
                            exclude_xst=self.exclude_xst,
                            log_callback=self.on_log,
                            cancel_event=self.cancel_event)
                    except Exception as e:
                        self.sig_status.emit(f"{ds} {sname} 补跑失败: {e}")
                        continue
                    records = [{
                        "code": s.code, "name": s.name, "tag": s.tag,
                        "market": s.market, "pct_chg": s.pct_chg,
                        "score": getattr(s, "score", None),
                    } for s in signals]
                    if not records:
                        records = [{"strategy": sname, "empty": True,
                                    "reason": "盘后无命中", "date": ds}]
                for rec in records:
                    rec["push_type"] = daily_push.PUSH_TYPE_POST
                daily_push.archive_closing_result(
                    self.base_dir, sname, records, ds)
                self.sig_status.emit(f"补跑 {ds} {sname}: {len(records)} 只")
        self.sig_done.emit()


class DailyPushPanel(QWidget):
    """主界面中栏「每日推送」面板（覆盖式弹层）。"""
    open_stock = pyqtSignal(str, str, object)
    close_requested = pyqtSignal()

    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self._worker = None
        self._backfill_attempted = set()
        self._build_ui()
        self._status.setText("打开后加载")

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self._mode = QComboBox()
        self._mode.addItem("单日", "day")
        self._mode.addItem("本月明细", "month")
        self._mode.addItem("本月汇总", "summary")
        disable_selector_wheel(self._mode)
        bar.addWidget(self._mode)
        self._date = QDateEdit()
        self._date.setCalendarPopup(True)
        self._date.setDisplayFormat("yyyy-MM-dd")
        self._date.setDate(QDate.currentDate())
        bar.addWidget(self._date)
        self._year = QSpinBox()
        self._year.setRange(2000, 2100)
        self._year.setValue(datetime.now().year)
        self._year.setFixedWidth(scaled_size(72))
        bar.addWidget(self._year)
        self._month = QComboBox()
        self._month.addItems([f"{m}月" for m in range(1, 13)])
        self._month.setCurrentIndex(datetime.now().month - 1)
        disable_selector_wheel(self._month)
        bar.addWidget(self._month)
        self._refresh_btn = QPushButton("刷新")
        self._refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self._refresh_btn)
        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.clicked.connect(self._abort)
        self._cancel_btn.setVisible(False)
        bar.addWidget(self._cancel_btn)
        self._status = QLabel("")
        self._status.setStyleSheet("color: gray; font-size: 12px;")
        bar.addWidget(self._status, 1)
        self._close_btn = QPushButton("关闭")
        self._close_btn.clicked.connect(self.close_requested.emit)
        bar.addWidget(self._close_btn)
        lay.addLayout(bar)

        self._table = _NavTable(0, 7)
        self._table.setHorizontalHeaderLabels(
            ["代码", "名称", "板块", "策略", "日期", "三日收益", "评分"])
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.cellClicked.connect(self._on_cell_clicked)
        # 滚轮只滚动列表；Ctrl+滚轮逐只换股；回车/→ 打开 K 线
        self._table.navActivated.connect(self._on_nav_activated)
        self._table.navPreview.connect(self._on_nav_activated)
        lay.addWidget(self._table, 1)

        self._mode.currentIndexChanged.connect(self._on_mode_changed)
        self._date.dateChanged.connect(lambda _d: self.refresh())
        self._year.valueChanged.connect(lambda _v: self.refresh())
        self._month.currentIndexChanged.connect(lambda _i: self.refresh())
        self._sync_mode_controls()

    def _sync_mode_controls(self):
        mode = self._mode.currentData()
        self._date.setVisible(mode == "day")
        self._year.setVisible(mode != "day")
        self._month.setVisible(mode != "day")

    def _on_mode_changed(self):
        self._sync_mode_controls()
        self.refresh()

    def _strategies(self):
        """取启用推送策略：优先从调度器读，MainWindow 本身没有该方法。"""
        sched = getattr(self.host, "scheduler", None)
        getter = getattr(sched, "_push_strategy_names", None)
        if not callable(getter):
            getter = getattr(self.host, "_push_strategy_names", None)
        try:
            return list(getter() if callable(getter) else [])
        except Exception:
            return []

    def _strategy_map(self):
        sched = getattr(self.host, "scheduler", None)
        return (getattr(sched, "_push_strategies", None)
                or getattr(self.host, "_push_strategies", None) or {})

    def _base_dir(self):
        return getattr(self.host, "_analysis_base_dir", "")

    def _current_year_month(self):
        return self._year.value(), self._month.currentIndex() + 1

    def _selected_date(self):
        return self._date.date().toString("yyyyMMdd")

    def _records(self):
        mode = self._mode.currentData()
        strategies = self._strategies()
        base = self._base_dir()
        if not base:
            return []
        if mode == "day":
            return daily_push.load_push_day(base, strategies, self._selected_date())
        year, month = self._current_year_month()
        records = daily_push.load_month(base, strategies, year, month)
        if mode == "summary":
            return daily_push.summarize_month(records)
        return records

    def refresh(self):
        if self._worker is not None and self._worker.isRunning():
            return
        records = self._records()
        self._render(records)
        self._maybe_backfill()

    def _render(self, records):
        self._table.setSortingEnabled(False)      # 逐行插入期间不能被排序打乱
        self._table.setRowCount(0)
        host = self.host
        name_map = host._current_name_map()
        boards = host._board_lookup()
        fwd_missing = []
        fwd_items = {}
        for row, rec in enumerate(records or ()):
            self._table.insertRow(row)
            code = str(rec.get("code", "") or "")
            code_item = QTableWidgetItem(code)
            code_item.setData(Qt.UserRole, rec)
            code_item.setTextAlignment(Qt.AlignCenter)
            self._table.setItem(row, 0, code_item)
            name = host._resolve_display_name(code, rec.get("name"), name_map)
            self._table.setItem(row, 1, self._center(name))
            self._table.setItem(row, 2, self._center(boards.get(code) or "—"))
            ptype = str(rec.get("push_type") or "盘中")
            strategy = host._short_strategy(rec.get("strategy", ""))
            self._table.setItem(row, 3, self._center(f"{strategy}（{ptype}）"))
            date_str = str(rec.get("date", "") or "")
            self._table.setItem(row, 4, self._center(host._short_date(date_str)))
            found, value = host._get_cached_fwd(code, date_str)
            item = host._make_fwd_item(value)
            if not found and date_str:
                fwd_missing.append((code, date_str))
                fwd_items[(code, date_str)] = item
            self._table.setItem(row, 5, item)
            self._table.setItem(row, 6, self._center(host._format_score(rec.get("score"))))
        finish_table_fill(self._table)            # 数值列按真值排 + 表头点击排序
        host._request_fwd_async(fwd_missing, {"numeric": False, "items": fwd_items})
        mode = self._mode.currentData()
        if mode == "summary" and records:
            total = sum(int(r.get("_count", 0) or 0) for r in records)
            self._status.setText(f"本月 {total} 次 / {len(records)} 只 / "
                                 f"{len({r.get('strategy') for r in records})} 个策略")
        elif records:
            self._status.setText(f"共 {len(records)} 条")
        else:
            self._status.setText("暂无推送记录")

    @staticmethod
    def _center(text):
        item = QTableWidgetItem(str(text or ""))
        item.setTextAlignment(Qt.AlignCenter)
        return item

    def _missing_dates(self):
        mode = self._mode.currentData()
        strategies = self._strategies()
        if not strategies:
            return []
        if mode == "day":
            ds = self._selected_date()
            if ds >= datetime.now().strftime("%Y%m%d"):
                return []
            return [] if all(daily_push.has_push_day(self._base_dir(), s, ds)
                             for s in strategies) else [ds]
        year, month = self._current_year_month()
        latest = str(getattr(self.host.provider, "get_latest_date", lambda: "")() or "")
        out = []
        d = datetime(year, month, 1)
        while d.month == month:
            ds = d.strftime("%Y%m%d")
            if (is_trade_day(d) and ds < datetime.now().strftime("%Y%m%d")
                    and (not latest or ds <= latest)):
                if not all(daily_push.has_push_day(self._base_dir(), s, ds)
                           for s in strategies):
                    out.append(ds)
            d += timedelta(days=1)
        return out

    def _maybe_backfill(self):
        dates = self._missing_dates()
        if not dates:
            return
        key = (self._year.value(), self._month.currentIndex() + 1
               if self._mode.currentData() != "day" else self._selected_date())
        if key in self._backfill_attempted:
            return
        self._backfill_attempted.add(key)
        self._refresh_btn.setEnabled(False)
        self._cancel_btn.setVisible(True)
        self._status.setText("正在用收盘数据补跑缺失日期...")
        worker = _BackfillWorker(
            self.host.scanner, self.host.provider, self._base_dir(),
            self._strategies(), self._strategy_map(),
            dates, self.host._build_prefixes(),
            not get_setting(self.host._settings, "inc_st"),
            not get_setting(self.host._settings, "inc_xst"),
            on_log=self.host._log)
        worker.sig_progress.connect(self._on_backfill_progress)
        worker.sig_status.connect(self._status.setText)
        worker.sig_done.connect(self._on_backfill_done)
        worker.finished.connect(self._on_backfill_finished)
        self._worker = worker
        worker.start()

    def _on_backfill_progress(self, cur, total):
        self._status.setText(f"补跑 {cur}/{total}...")

    def _on_backfill_done(self):
        self._worker = None
        self._render(self._records())

    def _on_backfill_finished(self):
        self._refresh_btn.setEnabled(True)
        self._cancel_btn.setVisible(False)
        if self._worker is not None:
            self._worker = None
            self._render(self._records())

    def _abort(self):
        if self._worker is not None:
            self._worker.abort()

    def _on_cell_clicked(self, row, _col):
        item = self._table.item(row, 0)
        rec = item.data(Qt.UserRole) if item is not None else None
        if not isinstance(rec, dict):
            return
        sig = Signal(code=rec.get("code", ""), name=rec.get("name", ""),
                      date=rec.get("date", ""), tag=rec.get("tag", ""),
                      market=rec.get("market", ""),
                      meta={"strategy": rec.get("strategy", "")})
        self.host._show_kline(rec.get("code", ""), rec.get("name", ""), sig=sig)

    def _on_nav_activated(self, _table, row):
        """Ctrl+滚轮换选中 / 回车：打开该行股票的 K 线（与点击同一套逻辑）。"""
        self._on_cell_clicked(row, 0)

    def refresh_if_relevant(self):
        mode = self._mode.currentData()
        if mode == "day":
            if self._selected_date() == datetime.now().strftime("%Y%m%d"):
                self.refresh()
        else:
            year, month = self._current_year_month()
            now = datetime.now()
            if (year, month) == (now.year, now.month):
                self.refresh()
