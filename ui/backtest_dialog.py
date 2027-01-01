# -*- coding: utf-8 -*-
"""规则回测窗口：参数填写、后台运行、结果展示、JSON 保存。"""
import json
import threading
from datetime import datetime

import pyqtgraph as pg
from PyQt5.QtCore import QDate, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QDoubleSpinBox,
    QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout,
)

from config import ROOT_DIR
from engine.rule_backtester import RuleBacktester
from ui.safe_worker import SafeWorker


class BacktestWorker(SafeWorker):
    sig_progress = pyqtSignal(int, int, str)
    sig_finished = pyqtSignal(object)

    def __init__(self, bt, strategy, params, parent=None):
        super().__init__(parent)
        self._bt = bt
        self._strategy = strategy
        self._params = params
        self._cancel_event = threading.Event()

    def request_stop(self):
        self._cancel_event.set()

    def _run(self):
        result = self._bt.run(
            strategy=self._strategy,
            start=self._params["start"],
            end=self._params["end"],
            capital=self._params["capital"],
            fee_config=self._params["fee"],
            flags=self._params["flags"],
            progress_callback=self.sig_progress.emit,
            cancel_event=self._cancel_event,
        )
        self.sig_finished.emit(result)


class BacktestDialog(QDialog):
    def __init__(self, main_window, parent=None):
        super().__init__(parent)
        self._mw = main_window
        self._worker = None
        self.setWindowTitle("规则回测")
        self.resize(960, 680)
        self._init_ui()

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        main_group = QGroupBox("回测参数")
        main_grid = QGridLayout(main_group)
        main_grid.setHorizontalSpacing(10)
        main_grid.setVerticalSpacing(8)

        main_grid.addWidget(QLabel("策略"), 0, 0)
        self._strategy_combo = QComboBox()
        self._strategy_combo.addItems(list(self._mw._strategies.keys()))
        idx = self._strategy_combo.findText("双上影冲高版")
        if idx >= 0:
            self._strategy_combo.setCurrentIndex(idx)
        self._strategy_combo.setMinimumWidth(150)
        main_grid.addWidget(self._strategy_combo, 0, 1)

        main_grid.addWidget(QLabel("开始日期"), 0, 2)
        self._start_edit = QDateEdit(QDate(2026, 7, 1))
        self._start_edit.setCalendarPopup(True)
        self._start_edit.setDisplayFormat("yyyyMMdd")
        self._start_edit.setFixedWidth(110)
        main_grid.addWidget(self._start_edit, 0, 3)

        main_grid.addWidget(QLabel("结束日期"), 0, 4)
        self._end_edit = QDateEdit(QDate(2026, 8, 16))
        self._end_edit.setCalendarPopup(True)
        self._end_edit.setDisplayFormat("yyyyMMdd")
        self._end_edit.setFixedWidth(110)
        main_grid.addWidget(self._end_edit, 0, 5)
        main_grid.setColumnStretch(6, 1)

        self._limit_up_skip = QCheckBox("涨停跳过")
        self._limit_up_skip.setChecked(True)
        self._limit_down_next_open = QCheckBox("跌停次日开盘卖")
        self._limit_down_next_open.setChecked(True)
        self._suspension_skip = QCheckBox("停牌跳过")
        self._suspension_skip.setChecked(True)
        flag_row = QHBoxLayout()
        flag_row.addWidget(QLabel("交易例外"))
        flag_row.addWidget(self._limit_up_skip)
        flag_row.addWidget(self._limit_down_next_open)
        flag_row.addWidget(self._suspension_skip)
        flag_row.addStretch()
        main_grid.addLayout(flag_row, 1, 0, 1, 7)
        root.addWidget(main_group)

        self._advanced_toggle = QPushButton("高级参数 ▸")
        self._advanced_toggle.setCheckable(True)
        self._advanced_toggle.setFixedHeight(26)
        self._advanced_toggle.toggled.connect(self._on_toggle_advanced)
        root.addWidget(self._advanced_toggle)

        self._advanced_group = QGroupBox("资金与费用")
        adv_form = QFormLayout(self._advanced_group)
        self._capital_spin = QDoubleSpinBox()
        self._capital_spin.setRange(1.0, 1_000_000_000.0)
        self._capital_spin.setValue(40000.0)
        adv_form.addRow("本金", self._capital_spin)

        self._slippage_spin = QDoubleSpinBox()
        self._slippage_spin.setRange(0.0, 5.0)
        self._slippage_spin.setValue(0.2)
        self._slippage_spin.setSuffix(" %")
        adv_form.addRow("滑点", self._slippage_spin)

        self._commission_spin = QDoubleSpinBox()
        self._commission_spin.setRange(0.0, 10.0)
        self._commission_spin.setValue(2.5)
        self._commission_spin.setSuffix(" 万")
        adv_form.addRow("佣金", self._commission_spin)

        self._min_commission_spin = QDoubleSpinBox()
        self._min_commission_spin.setRange(0.0, 100.0)
        self._min_commission_spin.setValue(5.0)
        adv_form.addRow("最低佣金", self._min_commission_spin)

        self._stamp_spin = QDoubleSpinBox()
        self._stamp_spin.setRange(0.0, 1.0)
        self._stamp_spin.setValue(0.05)
        self._stamp_spin.setSuffix(" %")
        adv_form.addRow("印花税", self._stamp_spin)

        self._advanced_group.setVisible(False)
        root.addWidget(self._advanced_group)

        self._start_btn = QPushButton("开始回测")
        self._cancel_btn = QPushButton("取消")
        self._close_btn = QPushButton("关闭")
        self._start_btn.clicked.connect(self._on_start)
        self._cancel_btn.clicked.connect(self._on_cancel)
        self._close_btn.clicked.connect(self.reject)
        btn_row = QHBoxLayout()
        btn_row.addWidget(self._start_btn)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addStretch()
        btn_row.addWidget(self._close_btn)
        root.addLayout(btn_row)

        self._tabs = QTabWidget()
        self._trade_table = QTableWidget(0, 8)
        self._trade_table.setHorizontalHeaderLabels(
            ["代码", "名称", "U日", "P日", "买入价", "卖出日", "卖出价", "收益率"])
        self._tabs.addTab(self._trade_table, "交易明细")
        self._summary_label = QLabel("尚未运行")
        self._tabs.addTab(self._summary_label, "汇总")
        self._equity_plot = pg.PlotWidget()
        self._tabs.addTab(self._equity_plot, "资金曲线")
        root.addWidget(self._tabs, 1)

    def _on_toggle_advanced(self, checked):
        self._advanced_group.setVisible(checked)
        self._advanced_toggle.setText("高级参数 ▾" if checked else "高级参数 ▸")

    def _params(self):
        strategy_name = self._strategy_combo.currentText()
        strategy = self._mw._strategies.get(strategy_name)
        return strategy, {
            "start": self._start_edit.date().toString("yyyyMMdd"),
            "end": self._end_edit.date().toString("yyyyMMdd"),
            "capital": self._capital_spin.value(),
            "fee": {
                "slippage_pct": self._slippage_spin.value(),
                "commission_rate": self._commission_spin.value() / 10000.0,
                "commission_min": self._min_commission_spin.value(),
                "stamp_tax": self._stamp_spin.value() / 100.0,
            },
            "flags": {
                "skip_limit_up": self._limit_up_skip.isChecked(),
                "limit_down_next_open": self._limit_down_next_open.isChecked(),
                "skip_suspension": self._suspension_skip.isChecked(),
            },
        }

    def _on_start(self):
        strategy, params = self._params()
        if strategy is None:
            return
        self._start_btn.setEnabled(False)
        hash_fn = getattr(self._mw, "_analysis_strategy_hash", None)
        strategy_hash = hash_fn(strategy) if callable(hash_fn) else ""
        bt = RuleBacktester(self._mw.provider, self._mw.scanner,
                            str(ROOT_DIR), strategy_hash=strategy_hash)
        self._worker = BacktestWorker(bt, strategy, params, parent=self)
        self._worker.sig_progress.connect(self._on_progress)
        self._worker.sig_finished.connect(self._on_finished)
        self._worker.start()

    def _on_cancel(self):
        if self._worker is not None:
            self._worker.request_stop()
            self._cancel_btn.setEnabled(False)

    def _on_progress(self, current, total, date_str):
        self.setWindowTitle(f"规则回测 {current}/{total} {date_str}")

    def _on_finished(self, result):
        self._start_btn.setEnabled(True)
        self._cancel_btn.setEnabled(True)
        self._render_result(result)
        self._save_json(result)

    def _render_result(self, result):
        self._trade_table.setRowCount(len(result.trades))
        for r, t in enumerate(result.trades):
            values = [t.code, t.name, t.u_date, t.p_date, str(t.buy_price),
                      t.sell_date, str(t.sell_price), f"{t.net_return_pct:+.2f}%"]
            for c, v in enumerate(values):
                self._trade_table.setItem(r, c, QTableWidgetItem(str(v)))
        s = result.summary
        prefix = "已取消，结果不完整；" if getattr(result, "cancelled", False) else ""
        self._summary_label.setText(
            prefix +
            "口径：单仓、每日最多1笔（按P日跌幅倒序，取首个可成交信号）。 "
            f"总笔数 {s['total']} 胜率 {s.get('win_rate')} "
            f"平均收益 {s.get('avg_return_pct')}% "
            f"累计收益 {s.get('total_return_pct')}% "
            f"最大回撤 {s.get('max_drawdown_pct')}% "
            f"最大连续亏损 {s.get('max_consecutive_losses')}"
        )
        self._equity_plot.clear()
        if result.equity_curve:
            xs = list(range(len(result.equity_curve)))
            ys = [v[1] for v in result.equity_curve]
            self._equity_plot.plot(xs, ys)

    def _save_json(self, result):
        out_dir = ROOT_DIR / "data_analysis" / "回测"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        payload = {
            "strategy": result.strategy_name,
            "start": result.start,
            "end": result.end,
            "capital": result.capital,
            "cancelled": bool(getattr(result, "cancelled", False)),
            "selection_rule": "single_position_first_tradable_per_day",
            "summary": result.summary,
            "verdict": result.verdict,
            "trades": [
                {"code": t.code, "name": t.name, "u_date": t.u_date,
                 "p_date": t.p_date, "buy_date": t.buy_date,
                 "buy_price": t.buy_price, "sell_date": t.sell_date,
                 "sell_price": t.sell_price,
                 "gross_return_pct": t.gross_return_pct,
                 "fee_pct": t.fee_pct, "net_return_pct": t.net_return_pct}
                for t in result.trades
            ],
        }
        path = out_dir / f"{result.strategy_name}_{result.start}_{result.end}_{stamp}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
