# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可回滚·贪恐V2】
#  · 纯新增文件：只读本地数据（data/emotion/*、market_data 的指数 .day），不写盘、不联网
#  · 只读 engine.emotion 落盘的产物，不调用其算法入口 → 算法回滚不影响本文件
#  · 作图区（_EmotionPlot）已抽到 ui/timeseries_plot.py，与概念追踪页共用一份
#  · 回退 = 删除本文件 + 撤掉 ui/main_window.py 的 4 处接线
#    （_build_right_panel 的堆叠 / _show_emotion_v2 / _close_emotion_v2 / 贪恐条 V2 按钮）
#    详见 docs/plan-emotion-index.md §11「回滚方式」
# ═══════════════════════════════════════════════════════════════════════════
"""贪恐指数 V2 面板：与 K 线同位置（右列上半区）切换显示。

4 个页签（页签名刻意极短：右列宽度有限，长名在 130% 字体缩放下会溢出）：
  Score   总览：7 档色带 + score/score_raw，可切到 V1 或 V2/V1 对照
  指数    score 与沪深300 双轴 + 情绪背离标记
  涨跌停  涨停/跌停家数 + 封板率（炸板率 = 100% − 封板率，不重复画线）
  概念    概念板块追踪（ui/concept_panel.py：等权涨跌幅折线 + 排行表）
         【特殊备注：可回滚·概念追踪】原来的「短线」「因子」两页已删（只删 UI），
         8 个因子仍是 Score 的输入、SHORT_TERM_WEIGHTS 也仍在引擎里一行未动。

设计约束（改动前请先读）：
  * 全流程只读 series.jsonl（649 行 / 1.1MB，毫秒级），**绝不在 UI 线程跑
    build_history()**（全市场抽取约 20 秒）——回放走 ui.safe_worker 后台线程；
  * 颜色一律走 ui.theme._tokens（不写裸 hex）；多序列分类色取 EMOTION_SERIES；
  * 面板与子图都声明 QSizePolicy.Ignored + 最小尺寸 0：否则 QStackedWidget.sizeHint()
    会取所有页的最大值，反过来把右列顶宽（K 线区被挤小）。
"""

import math
import os
import struct
from datetime import datetime, timedelta

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import QDate, QPoint, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QTabWidget, QVBoxLayout, QWidget,
)

from engine.emotion import config as emo_config
from engine.emotion import store as emo_store
from ui.safe_worker import SafeWorker
from ui import plot_settings
# 作图区已搬到 ui/timeseries_plot.py；这里按旧名 re-export，既有 import 与测试照旧
from ui.timeseries_plot import (_EmotionPlot, _HEADROOM, _NICE_MANTISSAS,
                                _nice_upper, _num, _rgba)
from ui.theme import _tokens as theme_tokens
from ui.utils import disable_scroll_on_selectors, fs, scaled_size

# TDX .day 记录：date, open, high, low, close(float), amount(float), vol, reserved
_DAY_STRUCT = struct.Struct("IIIIIfII")
_INDEX_MARKET = "sh"        # 沪深300 / 中证1000 都在沪市 vipdoc 下

# 范围下拉 → 回看的自然日数（不是交易日数，仅为界面过滤用）
_RANGE_DAYS = {"1月": 30, "3月": 90, "6月": 180}

# 贪恐页 UI 状态持久化（和概念页共用 ui/plot_settings，键前缀 emotion/ui/*）。
# view_offset / view_visible 是用户手动缩放后的「距末尾偏移（根数）+ 可见根数」；
# 用相对偏移而不是绝对下标，这样新增一个交易日后下次打开仍然能停在同样的窗口。
_UI_SECTION = "emotion/ui"
_UI_SPEC = {
    "range": (str, "6月"),
    "curve": (str, "V2"),
    "custom_start": (str, ""),
    "custom_end": (str, ""),
    "view_offset": (float, 0.0),
    "view_visible": (float, 0.0),
    "limit_view_offset": (float, 0.0),
    "limit_view_visible": (float, 0.0),
}

def _esc(text):
    """图例/说明是富文本，名称里的 & < > 要转义（当前没有，防以后加）。"""
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))

# 页签顺序（_on_tab_changed 按索引回查用）
# 【特殊备注：可回滚·概念追踪】原「短线」「因子」两页已删（只删 UI）：8 个因子仍是
# Score 的输入、SHORT_TERM_WEIGHTS 也仍在 engine/emotion/config.py 里，一行未动。
_TAB_KEYS = ("score", "limit", "concept")


def _intraday_key(snap):
    """盘中叠加快照的指纹：没变就不重绘（保住缩放/十字光标）。"""
    if not snap:
        return None
    return (str(snap.get("date") or ""), str(snap.get("quote_at") or ""),
            snap.get("score"), snap.get("score_raw"), snap.get("divergence"))


# ── 【特殊备注：可回滚·贪恐V2】「每条线是什么」（图例行 + ? 浮层共用）──────
# 口径全部抄自 engine/emotion/config.py 与 engine/emotion/features.py，改口径要一起改。
_TAB_TITLES = {"score": "贪恐", "limit": "涨跌停", "concept": "概念追踪"}

# 供说明浮层末尾统一提示（涨跌停页是家数/百分比，不适用）
_HINT_COMMON = "除涨跌停页外，曲线都是 0~100 的滚动分位（0=历史最悲观，100=历史最乐观）"
# 逐页提示：概念页画的是涨跌幅、不是 0~100 分位，套 _HINT_COMMON 会误导
_TAB_HINTS = {"score": _HINT_COMMON,
              "limit": "涨跌停页左轴是家数、右轴是百分比；不适用「0~100 分位」的说法"}

_TAB_HELP = {
    "score": (
        ("V2总分", "8 个因子分位按权重合成后再做 EMA(3) 平滑；等级/趋势/Δ/周期/背离都用这条线"),
        ("V2原始", "平滑前的当日合成值（虚线）；抖动大、反应快，冲到总分上方常是情绪骤变的第一信号"),
        ("V1指数", "旧版贪恐指数（engine/fear_greed.py 的 3 日定点权重口径），只作对照，不参与 V2 计算"),
        ("上证/深证/沪深300", "勾选后画在右轴（点位）；用来和情绪做背离对照"),
    ),
    "limit": (
        ("涨停", "全市场收盘封涨停的家数（真实涨停价口径，按分取整；日线近似，不含盘中打开过程）"),
        ("跌停", "全市场收盘跌停的家数"),
        ("封板率", "右轴 %：收盘仍封住 ÷ 盘中触板（炸板率 = 100% − 封板率，不再重复画线）"),
    ),
    # 概念页的线随「当日选股结果」变（每天上榜的板块不同），说明浮层由
    # ui.concept_panel.ConceptPage.help_rows() 动态给出，这里不放静态条目。
}


def read_index_closes(data_dir, code, market="sh"):
    """读本地指数日线收盘价（.day 二进制，价格 ×100）。取不到返回 {}。

    只读 vipdoc/{market}/lday/{market}{code}.day；文件缺失（换机没下指数）时
    返回空字典，调用方据此把右轴曲线与背离判定标成「数据缺失」。
    """
    if not data_dir:
        return {}
    path = os.path.join(str(data_dir), "vipdoc", market, "lday",
                        f"{market}{code}.day")
    try:
        size = os.path.getsize(path)
    except OSError:
        return {}
    if size < 32 or size % 32:
        return {}
    try:
        with open(path, "rb") as fh:
            buf = fh.read()
    except OSError:
        return {}
    out = {}
    for off in range(0, len(buf) - 31, 32):
        rec = _DAY_STRUCT.unpack_from(buf, off)
        out[str(rec[0])] = rec[4] / 100.0
    return out
# ── 回放后台线程 ────────────────────────────────────────────────────────────
class _EmotionReplayWorker(SafeWorker):
    """后台全量回放贪恐 V2 序列（全市场抽取约 20 秒，绝不放在 UI 线程）。

    注意：回放**不带 start/end 过滤**。分位窗口是 500 个交易日，若只回放近一个月，
    归一化基准会退化，算出的 score 与线上不可比。
    """

    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal(dict)

    def __init__(self, provider, tdx_path, parent=None):
        super().__init__(parent)
        self._provider = provider
        self._tdx_path = tdx_path

    def _run(self):
        from engine.emotion import EmotionEngine
        engine = EmotionEngine(self._provider, tdx_path=self._tdx_path,
                               log=self.sig_log.emit)
        res = engine.build_history() or {}
        self.sig_done.emit(res)
# ── 面板 ────────────────────────────────────────────────────────────────────
class EmotionPanel(QWidget):
    """贪恐指数 V2 面板（右列上半区，与 K 线同位置切换）。

    参数
    ----
    data_dir  行情数据根目录（market_data），用于读沪深300 指数 .day；空则右轴不画。
    provider  数据源（仅「回放」用；不传则回放按钮禁用）。
    v1_loader 取 V1 历史序列的可调用对象，返回 [{date, value}, ...]；不传则 V1 不可选。
    log_cb    写主窗口日志的回调。
    settings  QSettings（概念页读「数据源」页签里的同花顺 Key；不传则自己开一份）。
    auto_refresh  概念页首次打开时自动取一次当日行情（测试里关掉，避免联网）。
    """

    sig_close = pyqtSignal()

    def __init__(self, parent=None, is_dark=True, data_dir="", provider=None,
                 v1_loader=None, log_cb=None, settings=None, auto_refresh=True):
        super().__init__(parent)
        self._is_dark = bool(is_dark)
        self._data_dir = data_dir or ""
        self._provider = provider
        self._v1_loader = v1_loader
        self._log_cb = log_cb
        self._settings = settings
        self._auto_refresh = bool(auto_refresh)
        self._rows = []
        self._rows_view = []
        # 【特殊备注：可回滚·贪恐V2】当日盘中快照（只内存叠加，绝不写 series.jsonl）
        self._intraday_snap = None
        self._intraday_applied = False
        self._v1_cache = None
        self._index_cache = None
        self._replay_worker = None
        self._help_pop = None      # 【特殊备注：可回滚·贪恐V2】「?」说明浮层
        # 【特殊备注：可回滚·概念追踪】第 4 页；_concept_only = 用户从空状态点进来过
        self._concept = None
        self._concept_only = False
        # 用户手动缩放后的视图（距末尾偏移, 可见根数）；与 QSettings 同步
        # 折线(score)与柱状(limit)各自独立保存缩放窗口
        self._saved_views = {"score": None, "limit": None}
        self._view_save_timer = QTimer(self)
        self._view_save_timer.setSingleShot(True)
        self._view_save_timer.setInterval(300)
        self._view_save_timer.timeout.connect(self._save_ui_state)
        # 不参与最小宽度计算：本面板是 QStackedWidget 的一页，顶宽会挤掉 K 线区
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setMinimumSize(0, 0)
        self._build_ui()
        self._restore_ui_state()
        for _key in ("score", "limit"):
            _plot = self._plots.get(_key)
            if _plot is not None:
                _plot._view_changed_cb = lambda k=_key: self._on_view_changed(k)
                _plot._view_reset_cb = lambda k=_key: self._on_view_reset(k)
        self.apply_theme(self._is_dark)

    def minimumSizeHint(self):
        return QSize(0, 0)

    # ── 构建 ────────────────────────────────────────────────────────────
    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(scaled_size(theme_tokens.SPACE["xs"]))

        top = QHBoxLayout()
        top.setContentsMargins(scaled_size(4), scaled_size(2), scaled_size(4), 0)
        top.setSpacing(scaled_size(theme_tokens.SPACE["xs"]))
        self._back_btn = QPushButton("← K线")
        self._back_btn.setFixedHeight(scaled_size(24))
        self._back_btn.setCursor(Qt.PointingHandCursor)
        self._back_btn.setToolTip("返回 K 线视图（点任意股票也会自动切回）")
        self._back_btn.clicked.connect(self.sig_close.emit)
        top.addWidget(self._back_btn)

        # 范围/曲线下拉刻意不配文字标签：右列窄，靠 tooltip 说明，省下横向空间
        self._range_combo = QComboBox()
        self._range_combo.addItems(["1月", "3月", "6月", "全部", "自定义"])
        self._range_combo.setToolTip("回看范围（按自然日过滤本地序列）")
        self._range_combo.setMinimumWidth(0)
        top.addWidget(self._range_combo)

        self._start_edit = QDateEdit()
        self._start_edit.setCalendarPopup(True)
        self._start_edit.setDisplayFormat("yyyy-MM-dd")
        self._start_edit.setVisible(False)
        self._end_edit = QDateEdit()
        self._end_edit.setCalendarPopup(True)
        self._end_edit.setDisplayFormat("yyyy-MM-dd")
        self._end_edit.setDate(QDate.currentDate())
        self._end_edit.setVisible(False)
        top.addWidget(self._start_edit)
        top.addWidget(self._end_edit)

        self._curve_combo = QComboBox()
        self._curve_combo.addItems(["V2", "V1", "对照"])
        self._curve_combo.setToolTip("V2：贪恐V2 总分；V1：旧版贪恐指数；对照：同轴对比\n"
                                     "仅作用于 Score 页签，其余页签无 V1 数据")
        self._curve_combo.setMinimumWidth(0)
        top.addWidget(self._curve_combo)

        # 三大指数勾选（贪恐页右轴，可选展示哪几个）
        self._index_checks = {}
        for key, label, mk in (("sh", "上证", "sh"), ("sz", "深证", "sz"),
                               ("hs300", "沪深300", "sh")):
            chk = QCheckBox(label)
            chk.setToolTip("勾选后在贪恐页右轴显示该指数点位")
            chk.setChecked(False)
            chk.stateChanged.connect(lambda *_a, _k=key: self._on_index_check(_k))
            self._index_checks[key] = chk
            top.addWidget(chk)

        top.addStretch()
        self._replay_btn = QPushButton("回放")
        self._replay_btn.setFixedHeight(scaled_size(24))
        self._replay_btn.setCursor(Qt.PointingHandCursor)
        self._replay_btn.setToolTip("用本地日线全量重算贪恐 V2 序列（约 20 秒，后台执行）")
        self._replay_btn.setEnabled(self._provider is not None)
        self._replay_btn.clicked.connect(self._on_replay)
        top.addWidget(self._replay_btn)
        # 【特殊备注：可回滚·贪恐V2】本页每条线的含义（短线/因子页有 8 条线，必须能查到）
        self._help_btn = QPushButton("?")
        self._help_btn.setFixedSize(scaled_size(24), scaled_size(24))
        self._help_btn.setCursor(Qt.PointingHandCursor)
        self._help_btn.setToolTip("本页每条线是什么意思")
        self._help_btn.clicked.connect(self._on_help)
        top.addWidget(self._help_btn)
        lay.addLayout(top)

        self._summary = QLabel("")
        self._summary.setContentsMargins(scaled_size(6), 0, scaled_size(6), 0)
        lay.addWidget(self._summary)

        # 【特殊备注：可回滚·贪恐V2】图例行：色块 + 名称，随页签/曲线模式重画。
        # 刻意不用 pyqtgraph 的图内图例：本面板是窄列 + 双轴，图内图例会参与图内布局，
        # 有挤动右轴 ViewBox 几何（_sync_right_geometry）的风险；QLabel 富文本最稳。
        self._legend_lbl = QLabel("")
        self._legend_lbl.setTextFormat(Qt.RichText)
        self._legend_lbl.setWordWrap(True)
        self._legend_lbl.setContentsMargins(scaled_size(6), 0, scaled_size(6), 0)
        lay.addWidget(self._legend_lbl)

        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        self._tabs.tabBar().setExpanding(False)
        self._tabs.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self._plots = {}
        for key, title in (("score", "贪恐"), ("limit", "涨跌停")):
            plot = _EmotionPlot()
            self._plots[key] = plot
            self._tabs.addTab(plot, title)
        # 【特殊备注：可回滚·概念追踪】第 4 页 = 概念板块追踪（整页 widget，不再只是一张图）。
        # 回退：删掉下面 5 行 + ConceptPage 导入，并把页签循环改回 5 页。
        from ui.concept_panel import ConceptPage
        self._concept = ConceptPage(
            is_dark=self._is_dark, provider=self._provider, settings=self._settings,
            log_cb=self._log_cb, auto_refresh=self._auto_refresh)
        self._plots["concept"] = self._concept._plot
        self._tabs.addTab(self._concept, "概念")
        self._tabs.setTabToolTip(3, "概念板块追踪（同花顺概念/细分行业等权涨跌幅）")
        lay.addWidget(self._tabs, 1)

        # 空状态：本地还没有 series.jsonl 时给出明确出口，避免用户以为界面坏了
        self._empty = QWidget()
        empty_lay = QVBoxLayout(self._empty)
        empty_lay.setContentsMargins(0, 0, 0, 0)
        empty_lay.addStretch()
        self._empty_lbl = QLabel("暂无贪恐 V2 数据\n"
                                 "（需 data/emotion/series.jsonl，可用下方按钮用本地日线补建）")
        self._empty_lbl.setAlignment(Qt.AlignCenter)
        empty_lay.addWidget(self._empty_lbl)
        row = QHBoxLayout()
        row.addStretch()
        self._empty_btn = QPushButton("回放历史")
        self._empty_btn.setFixedHeight(scaled_size(26))
        self._empty_btn.setCursor(Qt.PointingHandCursor)
        self._empty_btn.setEnabled(self._provider is not None)
        self._empty_btn.clicked.connect(self._on_replay)
        row.addWidget(self._empty_btn)
        # 【特殊备注：可回滚·概念追踪】概念页不依赖贪恐序列：空状态直接给出口，
        # 否则异机首次使用（还没有 series.jsonl）根本点不到「概念」这一页
        self._empty_concept_btn = QPushButton("概念追踪")
        self._empty_concept_btn.setFixedHeight(scaled_size(26))
        self._empty_concept_btn.setCursor(Qt.PointingHandCursor)
        self._empty_concept_btn.clicked.connect(self._show_concept_tab)
        row.addWidget(self._empty_concept_btn)
        row.addStretch()
        empty_lay.addLayout(row)
        empty_lay.addStretch()
        lay.addWidget(self._empty, 1)
        self._empty.hide()

        self._range_combo.setCurrentText("6月")
        self._range_combo.currentTextChanged.connect(self._on_range_changed)
        self._start_edit.dateChanged.connect(self._on_custom_date_changed)
        self._end_edit.dateChanged.connect(self._on_custom_date_changed)
        self._curve_combo.currentTextChanged.connect(self._on_curve_changed)
        self._tabs.currentChanged.connect(self._on_tab_changed)
        disable_scroll_on_selectors(self)

    # ── UI 状态持久化（范围/曲线/自定义日期/手动缩放）────────────────────
    def _restore_ui_state(self):
        """构造末尾恢复上次的选择（blockSignals，坏值回落默认，绝不触发重绘）。"""
        settings = self._settings
        if settings is None:
            return
        state = plot_settings.load(_UI_SECTION, _UI_SPEC, settings)
        ranges = [self._range_combo.itemText(i)
                  for i in range(self._range_combo.count())]
        if state["range"] in ranges:
            self._range_combo.blockSignals(True)
            self._range_combo.setCurrentText(state["range"])
            self._range_combo.blockSignals(False)
        curves = [self._curve_combo.itemText(i)
                  for i in range(self._curve_combo.count())]
        if state["curve"] in curves:
            self._curve_combo.blockSignals(True)
            self._curve_combo.setCurrentText(state["curve"])
            self._curve_combo.blockSignals(False)
        for edit, key in ((self._start_edit, "custom_start"),
                          (self._end_edit, "custom_end")):
            day = QDate.fromString(state[key], "yyyyMMdd")
            if day.isValid():
                edit.blockSignals(True)
                edit.setDate(day)
                edit.blockSignals(False)
        custom = self._range_combo.currentText() == "自定义"
        self._start_edit.setVisible(custom)
        self._end_edit.setVisible(custom)
        if state["view_offset"] > 0 and state["view_visible"] > 0:
            self._saved_views["score"] = (float(state["view_offset"]),
                                          float(state["view_visible"]))
        if state["limit_view_offset"] > 0 and state["limit_view_visible"] > 0:
            self._saved_views["limit"] = (float(state["limit_view_offset"]),
                                          float(state["limit_view_visible"]))

    def _save_ui_state(self):
        settings = self._settings
        if settings is None:
            return
        s_off, s_vis = self._saved_views["score"] or (0.0, 0.0)
        l_off, l_vis = self._saved_views["limit"] or (0.0, 0.0)
        plot_settings.save(_UI_SECTION, {
            "range": self._range_combo.currentText(),
            "curve": self._curve_combo.currentText(),
            "custom_start": self._start_edit.date().toString("yyyyMMdd"),
            "custom_end": self._end_edit.date().toString("yyyyMMdd"),
            "view_offset": float(s_off),
            "view_visible": float(s_vis),
            "limit_view_offset": float(l_off),
            "limit_view_visible": float(l_vis),
        }, settings)

    def _on_view_changed(self, key):
        """用户手动缩放/平移某图：记下距末尾偏移 + 可见根数，300ms 后落盘。"""
        try:
            plot = self._plots.get(key)
            n = len(plot._dates) if plot is not None else 0
            if n <= 1:
                return
            x0, x1 = plot.getPlotItem().vb.viewRange()[0]
            if not (np.isfinite(x0) and np.isfinite(x1)) or x1 <= x0:
                return
            self._saved_views[key] = (float(n - x0), float(x1 - x0))
            self._view_save_timer.start()
        except Exception:
            pass

    def _on_view_reset(self, key):
        """双击复位：清掉该图保存的缩放，避免下次刷新又跳回旧窗口。"""
        self._view_save_timer.stop()
        self._saved_views[key] = None
        self._save_ui_state()

    def _clear_saved_view(self):
        """用户改区间后应铺满新区间：丢掉两图旧的手动缩放。"""
        self._view_save_timer.stop()
        for key in ("score", "limit"):
            self._saved_views[key] = None
            plot = self._plots.get(key)
            if plot is not None:
                plot._view_pin = None
                plot._view_dates = None

    def _apply_saved_view(self, key):
        """render 后应用持久化的 X 窗口（新交易日到来时按相对偏移平移）。"""
        saved = self._saved_views.get(key)
        if not saved:
            return
        plot = self._plots.get(key)
        if plot is None:
            return
        dates = tuple(plot._dates or ())
        n = len(dates)
        if n <= 1:
            return
        # 同一天数轴上的手动缩放已由 _view_pin 还原；这里只在 pin 失效时补。
        if plot._view_pin is not None and plot._view_dates == dates:
            return
        try:
            offset, visible = saved
            x0 = n - float(offset)
            x1 = x0 + float(visible)
            x0 = max(-0.5, x0)
            x1 = min(n - 0.5, x1)
            if x1 - x0 < 1.0:
                return
            vb = plot.getPlotItem().vb
            vb.setXRange(x0, x1, padding=0)
            plot._view_pin = vb.viewRange()
            plot._view_dates = dates
        except Exception:
            pass

    # ── 主题 ────────────────────────────────────────────────────────────
    def _field_qss(self, tp, cls):
        return (
            f"{cls} {{ background: {tp['input']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 {scaled_size(6)}px; font-size: {fs(15)}px; }}"
            f"{cls} QAbstractItemView {{ background: {tp['surface']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; }}"
        )

    def _tool_btn_qss(self, tp):
        return (
            f"QPushButton {{ background: {tp['surface_raised']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 {scaled_size(8)}px; font-size: {fs(15)}px; }}"
            f"QPushButton:hover {{ background: {tp['hover']}; border-color: {tp['focus']}; }}"
            f"QPushButton:disabled {{ color: {tp['border_disabled']}; }}"
        )

    def _tabs_qss(self, tp):
        return (
            f"QTabWidget::pane {{ border: 1px solid {tp['border']}; "
            f"background: {tp['canvas_deep']}; }}"
            f"QTabBar::tab {{ background: {tp['surface_raised']}; color: {tp['text_muted']}; "
            f"border: 1px solid {tp['border']}; border-bottom: none; "
            f"padding: {scaled_size(2)}px {scaled_size(9)}px; font-size: {fs(15)}px; }}"
            f"QTabBar::tab:selected {{ background: {tp['canvas_deep']}; color: {tp['text']}; "
            f"border-top: 2px solid {tp['info']}; }}"
            f"QTabBar::tab:disabled {{ color: {tp['border_disabled']}; }}"
        )

    def apply_theme(self, is_dark):
        self._is_dark = bool(is_dark)
        tp = theme_tokens.palette(self._is_dark)
        self._back_btn.setStyleSheet(self._tool_btn_qss(tp))
        self._replay_btn.setStyleSheet(self._tool_btn_qss(tp))
        self._empty_btn.setStyleSheet(self._tool_btn_qss(tp))
        self._empty_concept_btn.setStyleSheet(self._tool_btn_qss(tp))
        for widget in (self._range_combo, self._curve_combo):
            widget.setStyleSheet(self._field_qss(tp, "QComboBox"))
        for widget in (self._start_edit, self._end_edit):
            widget.setStyleSheet(self._field_qss(tp, "QDateEdit"))
        self._tabs.setStyleSheet(self._tabs_qss(tp))
        self._summary.setStyleSheet(
            f"color: {tp['text']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        self._help_btn.setStyleSheet(self._tool_btn_qss(tp))
        self._legend_lbl.setStyleSheet(
            f"color: {tp['text_muted']}; font-size: {fs(theme_tokens.FONT['xs'])}px;")
        self._empty_lbl.setStyleSheet(
            f"color: {tp['text_muted']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        for plot in self._plots.values():
            plot.apply_theme(tp)
        # 【特殊备注：可回滚·概念追踪】概念页自带下拉/按钮/表格，换肤要单独下发
        if self._concept is not None:
            self._concept.apply_theme(self._is_dark)
        # 色块颜色取自 palette，换肤后要按新主题重画一次
        self._update_legend()
    # ── 数据 ────────────────────────────────────────────────────────────
    def refresh(self):
        """读本地序列并重画。只读文件、毫秒级，可直接在 UI 线程调用。"""
        self._rows = self._rows_with_intraday(emo_store.load_series())
        has = bool(self._rows)
        keep = has or bool(self._concept_only)   # 从空状态点过「概念追踪」就留着页签
        self._tabs.setVisible(keep)
        self._empty.setVisible(not keep)
        if not has:
            self._summary.setText("")
            self._legend_lbl.setText("")
            self._legend_lbl.setVisible(False)
        else:
            self._render_all()
        self._sync_tab_chrome()

    # ── 【特殊备注：可回滚·贪恐V2】当日盘中值叠加（盘中自动刷新用）────────────
    def _rows_with_intraday(self, rows):
        """当日盘中快照追加在序列末尾；该日已有定稿行时不叠加（定稿优先）。

        【为什么只叠加在内存】盘中值是半日口径（成交额折算、指数缺失），写进
        series.jsonl 会污染回放序列——与 engine/emotion/intraday.py 的口径一致。
        """
        snap = self._intraday_snap
        date = str((snap or {}).get("date") or "")
        has_row = any(str(r.get("date")) == date for r in rows) if date else False
        if not date or has_row:
            self._intraday_applied = False
            return list(rows)
        self._intraday_applied = True
        return sorted(list(rows) + [snap], key=lambda r: str(r.get("date") or ""))

    def _intraday_note(self):
        """盘中叠加生效时的来源标注（空串 = 当前画的是历史定稿序列）。"""
        if not self._intraday_applied:
            return ""
        stamp = str((self._intraday_snap or {}).get("quote_at") or "")
        return ("当日实时 %s（半日口径）" % stamp) if stamp else "当日实时值（半日口径）"

    def set_intraday_snap(self, snap):
        """接收主窗口推来的当日盘中快照（只重绘，不落盘）。

        非交易日 / 收盘定稿后主窗口不再推送（传 None 或收盘快照都会被过滤掉），
        叠加拿掉后 refresh() 就自动回到序列里的定稿行。
        同一次计算重复推送会被指纹挡掉，避免无改动重绘把缩放/十字光标抖掉。
        """
        snap = snap if isinstance(snap, dict) and snap.get("intraday") else None
        if snap is not None and (snap.get("error") or snap.get("score") is None):
            snap = None
        if _intraday_key(snap) == _intraday_key(self._intraday_snap):
            return
        self._intraday_snap = snap
        self.refresh()

    def set_tab(self, key):
        """外部导航页签 key（greed/limit/concept）→ 内部页签并切换。"""
        mapping = {"greed": "score", "limit": "limit", "concept": "concept"}
        tab = mapping.get(key)
        if tab is None or tab not in _TAB_KEYS:
            return
        self._tabs.setVisible(True)
        self._empty.setVisible(False)
        idx = list(_TAB_KEYS).index(tab)
        self._tabs.setCurrentIndex(idx)
        self._on_tab_changed(idx)

    # ── 【特殊备注：可回滚·概念追踪】概念页的进入与顶部控件显隐 ───────────────
    def _show_concept_tab(self):
        """空状态下的出口：不依赖贪恐序列也能看概念页（异机首次使用很常见）。"""
        self._concept_only = True
        self._tabs.setVisible(True)
        self._empty.setVisible(False)
        idx = list(_TAB_KEYS).index("concept")
        self._tabs.setCurrentIndex(idx)
        self._on_tab_changed(idx)

    def _sync_tab_chrome(self):
        """概念页与贪恐页的顶部控件不是一套：切页时按需显隐，避免两套下拉同屏。"""
        is_concept = self._current_tab_key() == "concept"
        self._range_combo.setVisible(not is_concept)
        self._curve_combo.setVisible(not is_concept)
        self._replay_btn.setVisible(not is_concept)
        self._summary.setVisible(bool(self._rows) and not is_concept)
        if is_concept:
            self._update_legend()

    def _slice_rows(self):
        text = self._range_combo.currentText()
        rows = self._rows
        if text == "全部":
            return rows
        if text == "自定义":
            start = self._start_edit.date().toString("yyyyMMdd")
            end = self._end_edit.date().toString("yyyyMMdd")
            picked = [r for r in rows if start <= str(r.get("date", "")) <= end]
            return picked or rows
        days = _RANGE_DAYS.get(text, 180)
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
        picked = [r for r in rows if str(r.get("date", "")) >= cutoff]
        # 区间内无数据（本地序列较旧）时退回全部，而不是给用户一张空白图
        return picked or rows

    def _index_closes(self):
        if self._index_cache is None:
            self._index_cache = read_index_closes(self._data_dir,
                                                  emo_config.LARGE_CAP_INDEX)
        return self._index_cache

    def _v1_values(self, dates):
        """按日期取 V1 序列（无对应日期则 NaN，不插值）。"""
        if self._v1_loader is None:
            return None
        if self._v1_cache is None:
            try:
                self._v1_cache = list(self._v1_loader() or [])
            except Exception as exc:
                self._log(f"[贪恐V2] 读取 V1 历史失败: {exc}")
                self._v1_cache = []
        if not self._v1_cache:
            return None
        mapping = {str(h.get("date")): h.get("value") for h in self._v1_cache}
        return [_num(mapping.get(d)) for d in dates]

    # ── 渲染 ────────────────────────────────────────────────────────────
    def _render_all(self):
        self._rows_view = self._slice_rows()
        if not self._rows_view:
            return
        self._update_summary(self._rows_view[-1])
        self._render_score(self._rows_view)
        self._render_limit(self._rows_view)
        self._sync_tab_enabled()
        self._update_legend()

    def _update_summary(self, last):
        parts = [str(last.get("date", ""))]
        if (last.get("meta") or {}).get("intraday"):
            # 【特殊备注：可回滚·贪恐V2】来源标注：明确这一行是盘中半日口径、何时取的
            parts[0] = (parts[0] + " 实时 "
                        + str((last.get("meta") or {}).get("quote_at") or "")).strip()
        score = last.get("score")
        if score is not None:
            parts.append(f"{_num(score):.1f} {last.get('level') or ''}".strip())
        for key in ("trend", "cycle"):
            if last.get(key):
                parts.append(str(last[key]))
        for key, label in (("delta_1d", "Δ1"), ("delta_3d", "Δ3"), ("delta_5d", "Δ5")):
            val = last.get(key)
            if isinstance(val, (int, float)):
                parts.append(f"{label} {val:+.1f}")
        conf = last.get("confidence")
        if isinstance(conf, (int, float)):
            parts.append(f"置信 {conf:.2f}")
        meta = last.get("meta") or {}
        if meta.get("active_count"):
            parts.append(f"活跃 {meta['active_count']}")
        if meta.get("unreliable"):
            parts.append("⚠数据不可靠")
        if last.get("cycle_reliable") is False:
            parts.append("周期判定不可靠")
        self._summary.setText("  ·  ".join(p for p in parts if p))

    def _render_score(self, rows):
        dates = [str(r.get("date", "")) for r in rows]
        mode = self._curve_combo.currentText()
        curves = [{"name": "V2总分", "ys": [_num(r.get("score")) for r in rows],
                   "color": "info", "width": 2}]
        if mode in ("V2", "对照"):
            curves.append({"name": "V2原始", "ys": [_num(r.get("score_raw")) for r in rows],
                           "color": "text_muted", "width": 1, "dash": True})
        warn = ""
        if mode in ("V1", "对照"):
            v1 = self._v1_values(dates)
            if v1 is None:
                warn = "（本地无 V1 历史，先点「趋势 → 补建历史」）"
            else:
                curves.append({"name": "V1指数", "ys": v1, "color": "warn", "width": 2,
                               "dash": mode == "对照"})
        # 三大指数（勾选的画右轴点位）
        right = []
        for key, label, code, mk, color in (
                ("sh", "上证", "000001", "sh", "warn"),
                ("sz", "深证", "399001", "sz", "info"),
                ("hs300", "沪深300", "000300", "sh", "danger")):
            chk = self._index_checks.get(key)
            if chk is None or not chk.isChecked():
                continue
            closes = read_index_closes(self._data_dir, code, market=mk)
            ys = [_num(closes.get(d)) for d in dates]
            if any(v == v for v in ys):
                right.append({"name": label, "ys": ys, "color": color, "width": 1})
        last = rows[-1]
        note = f"周期 {last.get('cycle') or '-'} · 趋势 {last.get('trend') or '-'}{warn}"
        if last.get("cycle_reliable") is False:
            note += " · 周期判定不可靠"
        intraday_note = self._intraday_note()
        if intraday_note:
            note += " · " + intraday_note
        render_kw = {
            "dates": dates, "curves": curves, "bands": theme_tokens.EMOTION_LEVELS,
            "y_range": (0, 100), "y_lock": True, "note": note,
        }
        if right:
            render_kw["right_curves"] = right
            render_kw["right_label"] = "指数"
            render_kw["right_decimals"] = 2
            render_kw["right_unit"] = " 点"
        self._plots["score"].render(render_kw)
        self._apply_saved_view("score")

    def _on_index_check(self, _key):
        if self._rows:
            self._render_score(self._rows_view or self._rows)
            self._update_legend()

    def _render_limit(self, rows):
        dates = [str(r.get("date", "")) for r in rows]
        up = [_num((r.get("raw") or {}).get("limit_up_cnt")) for r in rows]
        down = [_num((r.get("raw") or {}).get("limit_down_cnt")) for r in rows]
        seal = [_num((r.get("raw") or {}).get("seal_rate")) for r in rows]
        # seal_rate 存的是 0~1 比例，右轴标的是「%」：不换算就会出现「0.6%」这种
        # 明明是 60% 却写成 0.6% 的读数。
        seal = [(v * 100.0 if v == v else v) for v in seal]
        meta = rows[-1].get("meta") or {}
        notes = []
        if meta.get("new_listing_excluded"):
            notes.append("已排除上市不足 %d 日的次新 %d 只"
                         % (emo_config.NEW_LISTING_MIN_BARS, meta["new_listing_excluded"]))
        self._plots["limit"].render({
            "dates": dates,
            # 柱子上叠着折线：alpha 调淡，封板率曲线才看得清
            "bars": [{"name": "涨停", "ys": up, "color": "danger",
                      "offset": -0.21, "width": 0.4, "alpha": 120},
                     {"name": "跌停", "ys": down, "color": "success",
                      "offset": 0.21, "width": 0.4, "alpha": 120}],
            # 封板率 + 炸板率 = 1，只留封板率（右轴即 1−封板率，不必画两条）
            "right_curves": [
                {"name": "封板率", "ys": seal, "color": "info", "width": 1},
            ],
            "right_label": "封板率 %",
            "left_decimals": 0, "left_unit": " 家",
            "right_decimals": 1, "right_unit": "%",
            "note": " · ".join([n for n in (notes + [self._intraday_note()]) if n]),
        })
        self._apply_saved_view("limit")

    # ── 交互 ────────────────────────────────────────────────────────────
    def _sync_tab_enabled(self):
        """V1 模式下指数/涨跌停两页没有对应数据 → 置灰（概念页与 V1/V2 无关，不置灰）。"""
        only_v2 = self._curve_combo.currentText() != "V1"
        for idx, key in enumerate(_TAB_KEYS):
            if key == "score":
                continue
            self._tabs.setTabEnabled(idx, only_v2 or key == "concept")

    def _on_range_changed(self, text):
        custom = text == "自定义"
        self._start_edit.setVisible(custom)
        self._end_edit.setVisible(custom)
        if custom and self._start_edit.date() < QDate(2020, 1, 1):
            self._start_edit.setDate(QDate.currentDate().addMonths(-6))
        self._clear_saved_view()
        self._save_ui_state()
        if self._rows:
            self._render_all()

    def _on_custom_date_changed(self, *_args):
        self._clear_saved_view()
        self._save_ui_state()
        if self._range_combo.currentText() == "自定义" and self._rows:
            self._render_all()

    def _on_curve_changed(self, _text):
        self._save_ui_state()
        if not self._rows:
            return
        self._render_score(self._rows_view or self._rows)
        self._sync_tab_enabled()
        self._update_legend()

    def _on_tab_changed(self, idx):
        # 页签切换后右轴几何/文本位置需要重算（隐藏页在切换前拿不到正确尺寸）
        if not (0 <= idx < len(_TAB_KEYS)):
            return
        key = _TAB_KEYS[idx]
        self._sync_tab_chrome()
        plot = self._plots.get(key)
        if key == "concept":
            # 【特殊备注：可回滚·概念追踪】概念页按需激活：没进过这一页就不做任何事
            if self._concept is not None:
                self._concept.activate()
            self._update_legend()
            return
        if plot is None:
            return
        plot._sync_right_geometry()
        plot._place_texts()
        self._update_legend()

    # ── 【特殊备注：可回滚·贪恐V2】图例与「每条线是什么」────────────────────
    def _current_tab_key(self):
        idx = self._tabs.currentIndex()
        if 0 <= idx < len(_TAB_KEYS):
            return _TAB_KEYS[idx]
        return _TAB_KEYS[0]

    def _update_legend(self):
        """按当前页签的 spec 重画图例行（含义查右侧「?」）。"""
        key = self._current_tab_key()
        plot = self._plots.get(key)
        items = plot.legend_items() if plot is not None else []
        if not items:
            self._legend_lbl.setText("")
            self._legend_lbl.setVisible(False)
            return
        parts = []
        for name, color, is_right in items:
            suffix = "（右轴）" if is_right else ""
            parts.append(f'<span style="color:{color}">&#9632;</span>&nbsp;'
                         f'{_esc(name)}{suffix}')
        self._legend_lbl.setText("&nbsp;&nbsp;&nbsp;".join(parts))
        self._legend_lbl.setVisible(True)

    def _on_help(self):
        """「?」：弹说明浮层（Qt.Popup，点别处自动关，非模态不挡主界面）。"""
        key = self._current_tab_key()
        if key == "concept" and self._concept is not None:
            rows = self._concept.help_rows()      # 概念页的线每天不一样 → 只能动态取
            hint = self._concept.help_hint()
        else:
            rows = _TAB_HELP.get(key) or ()
            hint = _TAB_HINTS.get(key, _HINT_COMMON)
        plot = self._plots.get(key)
        if not rows or plot is None:
            return
        if self._help_pop is not None:
            self._help_pop.close()
            self._help_pop = None
        tp = theme_tokens.palette(self._is_dark)
        colors = {nm: col for nm, col, _r in plot.legend_items()}
        pop = QFrame(self, Qt.Popup)
        pop.setFrameShape(QFrame.StyledPanel)
        pop.setStyleSheet(
            f"QFrame {{ background: {tp['surface_raised']};"
            f" border: 1px solid {tp['border']};"
            f" border-radius: {scaled_size(theme_tokens.RADIUS)}px; }}")
        box = QVBoxLayout(pop)
        box.setContentsMargins(scaled_size(12), scaled_size(10),
                               scaled_size(12), scaled_size(10))
        box.setSpacing(scaled_size(6))
        head = QLabel(f"<b>{_esc(_TAB_TITLES.get(key, key))}</b> —— 每条线是什么")
        head.setStyleSheet(
            f"color: {tp['text']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        box.addWidget(head)
        lines = [
            f'<span style="color:{colors.get(nm, tp["text_muted"])}">&#9632;</span>'
            f'&nbsp;<b>{_esc(nm)}</b> —— {_esc(desc)}'
            for nm, desc in rows
        ]
        lines.append(f'<span style="color:{tp["text_muted"]}">'
                     f'{_esc(hint)}</span>')
        body = QLabel("<br>".join(lines))
        body.setTextFormat(Qt.RichText)
        body.setWordWrap(True)
        body.setMaximumWidth(scaled_size(430))
        body.setStyleSheet(
            f"color: {tp['text_muted']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        box.addWidget(body)
        close_btn = QPushButton("关闭")
        close_btn.setFixedHeight(scaled_size(24))
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setStyleSheet(self._tool_btn_qss(tp))
        close_btn.clicked.connect(pop.close)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        box.addLayout(btn_row)
        pop.adjustSize()
        pop.move(self._help_btn.mapToGlobal(
            QPoint(0, self._help_btn.height() + scaled_size(4))))
        pop.show()
        self._help_pop = pop

    def _on_replay(self):
        worker = self._replay_worker
        if worker is not None and worker.isRunning():
            self._log("[贪恐V2] 回放已在后台进行中")
            return
        if self._provider is None:
            self._log("[贪恐V2] 数据源未就绪，无法回放")
            return
        worker = _EmotionReplayWorker(self._provider, self._data_dir, parent=self)
        worker.sig_log.connect(self._log)
        worker.finished.connect(self._on_replay_finished)
        self._replay_worker = worker
        self._replay_btn.setEnabled(False)
        self._empty_btn.setEnabled(False)
        self._log("[贪恐V2] 开始后台回放（全量重算，约 20 秒）")
        worker.start()

    def _on_replay_finished(self):
        worker = self._replay_worker
        if worker is not None and not worker.isRunning():
            self._replay_worker = None
        enabled = self._provider is not None
        self._replay_btn.setEnabled(enabled)
        self._empty_btn.setEnabled(enabled)
        self.refresh()
        self._log("[贪恐V2] 回放结束，已刷新面板")

    def _log(self, msg):
        if self._log_cb is None:
            return
        try:
            self._log_cb(msg)
        except Exception:
            pass
