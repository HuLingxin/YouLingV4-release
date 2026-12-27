# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐 V2 / 概念追踪 · 共用作图区 —— 【特殊备注：可回滚·贪恐V2】
#  · 本文件只是「搬家」：_EmotionPlot 与 _nice_upper/_num/_rgba 原样取自
#    ui/emotion_panel.py（语义一字未改），两个面板都从这里导入
#  · ui/emotion_panel.py 仍按旧名 re-export（_EmotionPlot/_nice_upper/_num/_rgba），
#    既有 import 与测试无需改动 → 要回退只需把类搬回去
#  · 新增两处：_IndexDateAxis（索引→日期自适应刻度，替掉写死的 setTicks）与
#    十字光标的贴轴日期标签；两页共享，改一处两页都生效
# ═══════════════════════════════════════════════════════════════════════════
"""共用作图区：左/右双轴、色带、柱状叠加、hover 十字线读数、索引→日期轴。

只负责画，不负责取数：数据由 render(spec) 一次性传入并缓存为 self._spec，
换肤时重画同一份 spec 即可（见 ui/emotion_panel.py 与 ui/concept_panel.py）。

spec 键：dates / curves / right_curves / right_label / right_range /
         bars / bands / marks / y_range / note / empty_text /
         left_decimals / left_unit / right_decimals / right_unit
"""

import math

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import QSizePolicy

from ui.theme import _tokens as theme_tokens
from ui.utils import fs, scaled_size

# ── 【特殊备注：可回滚·贪恐V2】纵轴定量程 ────────────────────────────────────
# 顶部留 10% 余量：最高那根柱不顶到上边框（涨跌停页柱状图尤其明显）。
_HEADROOM = 1.10
# 上限取整用的「可读尾数」：1/1.5/2/2.5/3/4/5/6/8 再乘 10^k。
# 例：峰值 135 → 150；255 → 300；48 → 60（跟着实际数据自适应，不留大片空白）
_NICE_MANTISSAS = (1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0)


def _nice_upper(peak, headroom=_HEADROOM):
    """把纵轴上限抬到「带余量 + 可读刻度」的整数；非正输入返回 1.0。"""
    hi = float(peak) * float(headroom)
    if not (hi > 0):
        return 1.0
    base = 10.0 ** math.floor(math.log10(hi))
    for m in _NICE_MANTISSAS:
        cand = m * base
        if cand >= hi - 1e-9:
            return float(round(cand, 10))   # 去掉 0.6000000000000001 这类浮点尾巴
    return float(round(10.0 * base, 10))

# ── 取数辅助（全部只读，无副作用）────────────────────────────────────────────
def _num(value):
    """转 float；None / 非数 → NaN。曲线用 connect="finite" 留断点，绝不插值。"""
    try:
        if value is None:
            return float("nan")
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _rgba(color, alpha):
    c = QColor(color)
    if not c.isValid():
        c = QColor("#8b949e")
    return (c.red(), c.green(), c.blue(), int(alpha))

class _IndexDateAxis(pg.AxisItem):
    """索引轴 → 日期标签（MMDD）：刻度密度随**当前可见宽度**自适应。

    为什么不用 setTicks：显式刻度会覆盖 pyqtgraph 的 tickSpacing/tickValues/
    tickStrings（AxisItem.py 的 setTicks 实现），放大到刻度之间就一个标签都没有了。
    这里只覆盖两个钩子，而 pyqtgraph 每次重绘都会带着新的 (minVal, maxVal, size)
    重新回调 → 缩放、平移都自动重算。
    """

    # 可读的交易日步长；越大越疏（130% 字体下不叠字）
    SPACINGS = (1, 2, 3, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 250)
    MIN_LABEL_PX = 52          # 一个 MMDD 加两侧留白大约要这么宽

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._dates = []
        self.enableAutoSIPrefix(False)    # 索引不是量纲值，别被换成 k/M

    def set_dates(self, dates):
        """喂当前日轴（索引 i ↔ dates[i]）；空表时标签全空。"""
        self._dates = [str(d) for d in (dates or ())]

    def tickSpacing(self, minVal, maxVal, size):
        """按可见跨度挑「大约每 MIN_LABEL_PX 一个标签」的天数步长。"""
        span = max(1e-9, float(maxVal) - float(minVal))
        per_px = span / max(1.0, float(size))
        spaced = next((s for s in self.SPACINGS if s / per_px >= self.MIN_LABEL_PX),
                      self.SPACINGS[-1])
        return [(float(spaced), 0)]

    def tickStrings(self, values, scale, spacing):
        """索引 → MMDD；越界给空串（缩放时视图可能露出数据两端之外）。"""
        out = []
        for v in values:
            i = int(round(float(v) * float(scale or 1)))
            out.append(self._dates[i][4:] if 0 <= i < len(self._dates) else "")
        return out

# ── 作图区 ──────────────────────────────────────────────────────────────────
class _NoWheelViewBox(pg.ViewBox):
    """左栏里的图：滚轮只翻页不缩放（防误触），拖动平移/双击复位照旧。

    必须在「类级别」覆盖 wheelEvent：给实例赋属性改不掉 Qt 的虚函数分发，
    真实滚轮仍会走到 pyqtgraph 的缩放实现。
    """

    def wheelEvent(self, ev, axis=None):
        ev.ignore()


class _EmotionPlot(pg.PlotWidget):
    """贪恐 V2 通用作图区：左/右双轴、7 档色带、柱状叠加、hover 十字线读数。

    只负责画，不负责取数：所有数据由 render(spec) 一次性传入并缓存为 self._spec，
    换肤时重画同一份 spec 即可，不必重建数据模型。
    """

    def __init__(self, parent=None):
        super().__init__(parent=parent, viewBox=_NoWheelViewBox())
        self.setMenuEnabled(False)
        # 关键：不让本图参与「最小宽度」计算，避免 5 个页签把右列顶宽
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setMinimumSize(0, 0)
        self._pal = theme_tokens.palette(True)
        self._spec = {}
        self._dates = []
        self._readout_curves = []
        self._left_items = []
        self._right_items = []
        self._empty_shown = False

        pi = self.getPlotItem()
        # X 轴换成「索引 → 日期」自适应轴：刻度密度随可见宽度重算（见 _IndexDateAxis）
        pi.setAxisItems({"bottom": _IndexDateAxis(orientation="bottom")})
        # 右轴：第二个 ViewBox，与主轴共享 X、Y 独立（指数/涨跌停页签用）
        self._right_vb = _NoWheelViewBox()
        pi.showAxis("right")
        pi.scene().addItem(self._right_vb)
        pi.getAxis("right").linkToView(self._right_vb)
        self._right_vb.setXLink(pi)
        pi.vb.sigResized.connect(self._sync_right_geometry)

        # 【特殊备注：可回滚·贪恐V2】十字光标 = 竖线（吸附交易日）+ 横线（跟鼠标 y），
        # 再加左右两个值标签（左轴值 / 右轴换算值），范式同分时图 ui/time_share_chart.py。
        self._cross_vline = pg.InfiniteLine(angle=90, movable=False)
        self._cross_hline = pg.InfiniteLine(angle=0, movable=False)
        for item in (self._cross_vline, self._cross_hline):
            item.setZValue(20)
        self._cross_left = pg.TextItem("", anchor=(0, 0.5))
        self._cross_right = pg.TextItem("", anchor=(1, 0.5))
        # 贴轴日期标签：竖线正下方（x 轴上方）的第三个读数，补齐「上下左右」
        self._cross_xlabel = pg.TextItem("", anchor=(0.5, 0))
        self._readout = pg.TextItem(anchor=(0, 0))
        for item in (self._cross_left, self._cross_right, self._cross_xlabel,
                     self._readout):
            item.setZValue(30)
        self._note = pg.TextItem(anchor=(0, 1))
        self._note.setZValue(30)
        self._empty_item = pg.TextItem("暂无数据", anchor=(0.5, 0.5))
        self._empty_item.setZValue(30)
        for item in (self._cross_vline, self._cross_hline, self._cross_left,
                     self._cross_right, self._cross_xlabel, self._readout,
                     self._note, self._empty_item):
            pi.addItem(item, ignoreBounds=True)
            item.hide()
        self._cross_x = None
        self._cross_y = None
        self._cross_dates = None       # 上次十字光标落在哪份日轴上（轴变了不复活，免得漂在半空）
        self._left_fmt = (1, "")       # (小数位, 单位)，render 时按 spec 覆盖
        self._right_fmt = (1, "")
        # 【特殊备注：可回滚·贪恐V2】盘中每 2 分钟重绘一次，重绘不能把用户正在看的东西
        # 顶掉：手动缩放/平移的视图与鼠标位置（十字光标）都记下来，render 时还原。
        # 范式抄自 ui/concept_panel.py 的 ConceptPlot（概念页先做的，这里补齐其余三页）。
        self._view_pin = None          # 用户手动缩放/平移后的视图范围
        self._view_dates = None        # 上面那份视图对应的交易日轴（轴变了就作废）
        self._last_mouse = None        # 最后一次场景鼠标位置（重绘后按它复活十字光标）
        # 面板可挂这两个回调：手动缩放后保存视图；双击复位后清掉保存的视图。
        self._view_changed_cb = None
        self._view_reset_cb = None
        try:
            pi.vb.sigRangeChangedManually.connect(self._on_manual_range)
        except Exception:
            pass

        # rateLimit=60：鼠标每动一次就重拼 8~9 行读数文本太浪费（同分时图做法）
        self._mouse_proxy = pg.SignalProxy(self.scene().sigMouseMoved,
                                           rateLimit=60,
                                           slot=self._on_scene_mouse)
        pi.vb.sigRangeChanged.connect(self._place_texts)
        # 缩放/平移 X 后纵轴跟着「当前可见区间」自适应（否则缩到最近几天，上限还停在 600）
        self._y_fit_guard = False
        try:
            pi.vb.sigXRangeChanged.connect(self._fit_y_to_visible)
        except Exception:
            pass
        # 滚轮不缩放由 _NoWheelViewBox 在类级别保证（见其 docstring）：
        # 滚轮恢复成正常翻页，改区间用上方「回看范围」下拉，拖动平移/双击复位照旧。
        self._apply_plot_style()

    # ── 尺寸 ────────────────────────────────────────────────────────────
    def sizeHint(self):
        return QSize(scaled_size(320), scaled_size(220))

    def minimumSizeHint(self):
        return QSize(0, 0)

    # ── 主题 ────────────────────────────────────────────────────────────
    def _axis_font(self):
        f = QFont("Microsoft YaHei")
        f.setPixelSize(max(9, fs(13)))
        return f

    def _apply_plot_style(self):
        p = self._pal
        self.setBackground(p["canvas_deep"])
        self.showGrid(x=True, y=True, alpha=0.15)
        pi = self.getPlotItem()
        for name in ("left", "bottom", "right"):
            ax = pi.getAxis(name)
            ax.setPen(pg.mkPen(p["border"]))
            ax.setTextPen(pg.mkPen(p["text_muted"]))
            ax.setStyle(tickFont=self._axis_font())
            try:
                # 封板率这类 0~1 的比例轴，别被自动换成 200/400 加 (x0.001) 的写法
                ax.enableAutoSIPrefix(False)
                ax.autoSIPrefixScale = 1.0   # 关掉自动前缀后必须复位缩放，否则刻度仍被放大
                ax._updateLabel()
            except Exception:
                pass
        cross_pen = pg.mkPen(p["text_muted"], width=1, style=Qt.DashLine)
        self._cross_vline.setPen(cross_pen)
        self._cross_hline.setPen(cross_pen)
        self._cross_left.setColor(p["text"])
        self._cross_right.setColor(p["text"])
        self._cross_xlabel.setColor(p["text"])
        # 左上角悬停读数：pyqtgraph 默认浅灰(200,200,200)，浅色主题下几乎看不清，
        # 必须显式跟上正文色。
        self._readout.setColor(p["text"])
        f = self._axis_font()
        self._readout.setFont(f)
        self._note.setFont(f)
        self._empty_item.setFont(f)
        self._empty_item.setColor(p["text_muted"])

    def apply_theme(self, pal):
        """换肤：更新底色/坐标轴后按同一份 spec 重画（不重新取数）。"""
        self._pal = pal
        self._apply_plot_style()
        if self._spec:
            self.render(self._spec)

    def _color(self, key):
        """spec 里的颜色可以是 token 语义名，也可以是显式色值。"""
        if not key:
            return self._pal["text_muted"]
        return self._pal.get(key, key)

    # ── 绘制 ────────────────────────────────────────────────────────────
    def _clear_items(self):
        pi = self.getPlotItem()
        for item in self._left_items:
            try:
                pi.removeItem(item)
            except Exception:
                pass
        for item in self._right_items:
            try:
                self._right_vb.removeItem(item)
            except Exception:
                pass
        self._left_items = []
        self._right_items = []

    def _make_curve(self, x, curve, n):
        ys = np.asarray([_num(v) for v in (curve.get("ys") or [])], dtype=float)
        if ys.size != n:
            return None, None
        pen = pg.mkPen(self._color(curve.get("color")),
                       width=float(curve.get("width", 2)))
        if curve.get("dash"):
            pen.setStyle(Qt.DashLine)
        item = pg.PlotDataItem(x, ys, pen=pen, connect="finite")
        return item, ys

    def render(self, spec):
        """画一份 spec。

        spec 键：dates / curves / right_curves / right_label / right_range /
                 bars / bands / marks / y_range / note
        """
        self._spec = dict(spec or {})
        self._clear_items()
        pi = self.getPlotItem()
        self._dates = [str(d) for d in (self._spec.get("dates") or [])]
        n = len(self._dates)
        self._readout_curves = []
        # X 轴的日期标签交给自适应轴（刻度密度随缩放重算；这里不再 setTicks）
        self._set_axis_dates()
        if n == 0:
            pi.showAxis("right", show=False)
            self._hide_cross()
            self._note.hide()
            # 空文案可由 spec 覆盖（概念页要提示「点行情取数」，比干巴巴的「暂无数据」有用）
            self._empty_item.setText(str(self._spec.get("empty_text") or "暂无数据"))
            self._empty_item.show()
            self._empty_shown = True
            self._place_texts()
            return
        self._empty_item.hide()
        self._empty_shown = False
        # 【特殊备注：可回滚·贪恐V2】重绘前的「用户视图 / 鼠标位置」快照：
        # 盘中自动刷新不得把用户手动缩放的范围顶掉，也不该每次都把十字光标抖没
        dates = tuple(self._dates)
        pin = self._view_pin if dates == self._view_dates else None
        if pin is None:
            self._view_pin = None
            self._view_dates = None
        cross = (self._last_mouse
                 if (self._cross_x is not None and dates and dates == self._cross_dates)
                 else None)
        self._hide_cross()
        # 横线两侧读数的格式：涨跌停页是「家」、指数页是「点」，其余是 0~100 的分位
        self._left_fmt = (int(self._spec.get("left_decimals", 1)),
                          str(self._spec.get("left_unit") or ""))
        self._right_fmt = (int(self._spec.get("right_decimals", 1)),
                           str(self._spec.get("right_unit") or ""))
        x = np.arange(n, dtype=float)

        # 7 档色带（只在 Score 页签给，横向区域带 Z 值压到最底）
        for lo, hi, _label, color in (self._spec.get("bands") or ()):
            band = pg.LinearRegionItem(
                [lo, hi], orientation="horizontal", movable=False,
                brush=pg.mkBrush(_rgba(color, 30)), pen=pg.mkPen(None))
            band.setZValue(-10)
            pi.addItem(band)
            self._left_items.append(band)

        readout = []
        for bar in (self._spec.get("bars") or ()):
            ys = np.asarray([_num(v) for v in (bar.get("ys") or [])], dtype=float)
            if ys.size != n:
                continue
            item = pg.BarGraphItem(
                x=x + float(bar.get("offset", 0.0)),
                height=np.nan_to_num(ys),
                width=float(bar.get("width", 0.6)),
                # alpha 可按 spec 调低：柱子上还叠着折线时，淡一点才看得清线
                brush=pg.mkBrush(_rgba(self._color(bar.get("color")),
                                       int(bar.get("alpha", 210)))),
                pen=pg.mkPen(None))
            pi.addItem(item)
            self._left_items.append(item)
            # 读数带各自的小数位：涨跌停家数是整数（0 位），封板率 1 位
            readout.append((bar.get("name") or "", ys, self._left_fmt))

        for curve in (self._spec.get("curves") or ()):
            item, ys = self._make_curve(x, curve, n)
            if item is None:
                continue
            pi.addItem(item)
            self._left_items.append(item)
            readout.append((curve.get("name") or "", ys, self._left_fmt))

        right_curves = self._spec.get("right_curves") or ()
        pi.showAxis("right", show=bool(right_curves))
        if right_curves:
            pi.getAxis("right").setLabel(self._spec.get("right_label") or "")
            for curve in right_curves:
                item, ys = self._make_curve(x, curve, n)
                if item is None:
                    continue
                self._right_vb.addItem(item)
                self._right_items.append(item)
                readout.append((curve.get("name") or "", ys, self._right_fmt))
            r_range = self._spec.get("right_range")
            if r_range:
                self._right_vb.setYRange(r_range[0], r_range[1], padding=0.05)
            else:
                r_lo, r_hi = self._right_bounds()
                self._right_vb.disableAutoRange(axis="y")
                self._right_vb.setYRange(r_lo, r_hi, padding=0)
        self._sync_right_geometry()

        for mark in (self._spec.get("marks") or ()):
            pts = [(float(p[0]), float(p[1])) for p in (mark.get("pts") or ())
                   if p[1] == p[1]]
            if not pts:
                continue
            item = pg.ScatterPlotItem(
                [p[0] for p in pts], [p[1] for p in pts], symbol="o", size=9,
                brush=pg.mkBrush(self._color(mark.get("color"))),
                pen=pg.mkPen(self._pal["canvas_deep"], width=1))
            pi.addItem(item)
            self._left_items.append(item)

        pi.setXRange(-0.5, n - 0.5, padding=0)
        y_range = self._spec.get("y_range")
        if y_range:
            if self._spec.get("y_lock"):
                # 贪恐总分等「天生 0~100 的分位」：紧贴 0/100，锁定纵轴。
                # 否则 padding=0.02 会先扩成 -2~102，鼠标滚轮再一缩还能到负数/150。
                pi.vb.disableAutoRange(axis="y")
                pi.vb.setLimits(yMin=float(y_range[0]), yMax=float(y_range[1]))
                pi.vb.setMouseEnabled(x=True, y=False)
                pi.setYRange(y_range[0], y_range[1], padding=0)
            else:
                pi.vb.setLimits(yMin=None, yMax=None)
                pi.vb.setMouseEnabled(x=True, y=True)
                pi.setYRange(y_range[0], y_range[1], padding=0.02)
        else:
            # 【特殊备注：可回滚·贪恐V2】不再 enableAutoRange：自动贴合会让最高那根柱
            # 顶到上边框（涨跌停页），改成「按数据定量程 + 15% 余量」，与 K 线成交量一致。
            pi.vb.setLimits(yMin=None, yMax=None)
            pi.vb.setMouseEnabled(x=True, y=True)
            lo, hi = self._left_bounds()
            pi.disableAutoRange(axis="y")
            pi.setYRange(lo, hi, padding=0)
        self._readout_curves = readout
        if pin is not None:
            try:
                if y_range and self._spec.get("y_lock"):
                    # 纵轴锁定 0~100：只恢复 X，避免旧 pin 里越界的 Y 覆盖锁定。
                    pi.vb.setRange(xRange=pin[0], yRange=y_range, padding=0)
                else:
                    # 非锁定页（涨跌停）：只恢复 X，Y 按可见区间重新定量程，
                    # 否则缩到最近几天时上限还停在旧的大值（如 600）。
                    pi.vb.setRange(xRange=pin[0], padding=0)
                    self._fit_y_to_visible()
            except Exception:
                pass
        self._place_texts()
        # 初次渲染也让纵轴（含右轴）按「当前可见区间」定量程，
        # 与后续缩放/平移用同一套规则，避免首屏右轴从 0.42 起、缩放后变 0 起。
        self._fit_y_to_visible()
        if cross is not None:
            try:
                self._on_scene_mouse((cross,))
            except Exception:
                pass

    def _set_axis_dates(self):
        """把当前日轴喂给自适应 x 轴（索引 → MMDD）；普通轴则原样跳过。"""
        try:
            axis = self.getPlotItem().getAxis("bottom")
        except Exception:
            return
        if hasattr(axis, "set_dates"):
            axis.set_dates(self._dates)

    def mouseDoubleClickEvent(self, event):
        """双击 = 解除视图固定，回到默认范围（否则缩放一次就退不回来了）。"""
        self._view_pin = None
        self._view_dates = None
        super().mouseDoubleClickEvent(event)
        if self._spec:
            try:
                self.render(self._spec)
            except Exception:
                pass
        try:
            if self._view_reset_cb is not None:
                self._view_reset_cb()
        except Exception:
            pass

    # ── 量程 / 图例元数据（【特殊备注：可回滚·贪恐V2】）────────────────────
    def _series_bounds(self, groups):
        """若干 spec 分组里所有有效 y 的 (min, max)；全空返回 None。"""
        vals = []
        for key in groups:
            for s in (self._spec.get(key) or ()):
                for v in (_num(x) for x in (s.get("ys") or [])):
                    if v == v:
                        vals.append(v)
        if not vals:
            return None
        return min(vals), max(vals)

    def _left_bounds(self):
        """左轴按数据定量程：下限跟随数据（非负则贴 0），上限抬到可读刻度。"""
        b = self._series_bounds(("curves", "bars"))
        if b is None:
            return 0.0, 1.0
        lo, hi = b
        bottom = lo if lo < 0 else 0.0
        top = _nice_upper(hi)
        if top <= bottom:
            top = bottom + 1.0
        return bottom, top

    def _right_bounds(self):
        """右轴同理；右轴多是指数点位，下限不强行贴 0。"""
        b = self._series_bounds(("right_curves",))
        if b is None:
            return 0.0, 1.0
        lo, hi = b
        top = _nice_upper(hi)
        if top <= lo:
            top = lo + 1.0
        return lo, top

    def legend_items(self, with_kind=False):
        """图例数据：[(名称, 色值, 是否右轴[, 类型])]，顺序与作图顺序一致。

        with_kind=True 追加第 4 项：'bar'（柱状）或 'line'（折线），
        供调用方用不同色块/线段画图例。
        """
        out = []
        for key, is_right in (("bars", False), ("curves", False),
                              ("right_curves", True)):
            for s in (self._spec.get(key) or ()):
                name = s.get("name") or ""
                if name:
                    kind = "bar" if key == "bars" else "line"
                    item = (name, self._color(s.get("color")), is_right)
                    out.append(item + (kind,) if with_kind else item)
        for mark in (self._spec.get("marks") or ()):
            name = mark.get("name") or ""
            if name:
                item = (name, self._color(mark.get("color")), False)
                out.append(item + ("line",) if with_kind else item)
        return out

    @staticmethod
    def _fmt_value(val, fmt):
        """按 (小数位, 单位) 格式化；NaN → '--'。"""
        if val is None or val != val:
            return "--"
        dec, unit = fmt
        return ("{:.%df}" % dec).format(float(val)) + unit

    # ── 文本定位 / 十字线 ───────────────────────────────────────────────
    def _place_texts(self, *_args):
        try:
            vr = self.getPlotItem().vb.viewRect()
        except Exception:
            return
        if self._empty_shown:
            self._empty_item.setPos(vr.center().x(), vr.center().y())
            return
        note = (self._spec or {}).get("note") or ""
        # 十字光标激活时让位：note 也是贴下沿的说明文字，会和日期标签叠在一起。
        if note and self._cross_y is None:
            self._note.setText(note)
            # 同 _place_cross_labels：用显式 vmin（viewRect 的 top/bottom 是反的），
            # note 锚点是 (0,1)（底部对齐），贴在下沿上方一点往里长。
            vmin = min(vr.top(), vr.bottom())
            self._note.setPos(vr.left() + vr.width() * 0.012,
                              vmin + vr.height() * 0.02)
            self._note.show()
        else:
            self._note.hide()
        # 缩放/平移后横线的两个值标签要跟着新视口重贴，否则会漂到框外
        if self._cross_y is not None:
            self._place_cross_labels()

    def _sync_right_geometry(self, *_args):
        try:
            self._right_vb.setGeometry(self.getPlotItem().vb.sceneBoundingRect())
            self._right_vb.linkedViewChanged(self.getPlotItem().vb,
                                             self._right_vb.XAxis)
        except Exception:
            pass

    # ── 【特殊备注：可回滚·贪恐V2】重绘时的「视图/光标」保命钩子 ──────────────
    def _on_manual_range(self, *_args):
        """用户滚轮/拖拽 = 手动视图：记下来，之后 render 还原它。"""
        try:
            self._view_pin = self.getPlotItem().vb.viewRange()
            self._view_dates = tuple(self._dates or ())
            if self._view_changed_cb is not None:
                self._view_changed_cb()
        except Exception:
            self._view_pin = None
            self._view_dates = None

    @staticmethod
    def _fmt_md(date_str):
        """交易日 '20261227' → '12.27'（十字光标/读数只显示月.日，够看且不占地方）。"""
        s = str(date_str or "")
        if len(s) >= 8 and s[:8].isdigit():
            return f"{s[4:6]}.{s[6:8]}"
        return s

    def _fit_y_to_visible(self, *_args):
        """纵轴上限跟着「当前可见 X 区间」走：缩到最近几天就按那几天的峰值定量程。

        y_lock（贪恐 0~100 分位）保持锁定；只有柱状页（涨跌停家数）需要自适应。
        用 _y_fit_guard 防住 setYRange → sigXRangeChanged 的递归。
        """
        if self._y_fit_guard or (self._spec or {}).get("y_lock"):
            return
        bars = (self._spec or {}).get("bars") or []
        if not bars:
            return
        try:
            x0, x1 = self.getPlotItem().vb.viewRange()[0]
        except Exception:
            return
        n = len(self._dates)
        if n <= 0:
            return
        i0 = max(0, int(math.floor(x0)))
        i1 = min(n - 1, int(math.ceil(x1)))
        if i1 < i0:
            return
        peak = 0.0
        for bar in bars:
            ys = bar.get("ys") or []
            for i in range(i0, min(i1 + 1, len(ys))):
                val = ys[i]
                if val is not None and val == val:
                    peak = max(peak, float(val))
        try:
            self._y_fit_guard = True
            self.getPlotItem().vb.setYRange(0.0, _nice_upper(peak) if peak > 0 else 1.0,
                                            padding=0)
            # 右轴（封板率等百分比曲线）同样按可见区间自适应，峰值上再加一点余量
            right = (self._spec or {}).get("right_curves") or []
            if right and self._right_vb.isVisible():
                rpeak = 0.0
                for curve in right:
                    ys = curve.get("ys") or []
                    for i in range(i0, min(i1 + 1, len(ys))):
                        val = ys[i]
                        if val is not None and val == val:
                            rpeak = max(rpeak, float(val))
                if rpeak > 0:
                    if rpeak <= 1.0:
                        # 0~1 的比例：按 5% 一档取上限（峰值上浮 5% 再向上取整到 .05），
                        # 比 _nice_upper 的 1/1.2/1.5 档更细，避免 0.73 直接顶到 1.0
                        rhi = min(1.0, math.ceil(rpeak * 1.05 / 0.05) * 0.05)
                    else:
                        rhi = _nice_upper(rpeak)
                    self._right_vb.setYRange(0.0, rhi, padding=0)
        except Exception:
            pass
        finally:
            self._y_fit_guard = False

    def _hide_cross(self):
        """整体隐藏十字光标（竖线 / 横线 / 两个值标签 / 读数块）。"""
        was_active = self._cross_y is not None
        self._cross_x = None
        self._cross_y = None
        for item in (self._cross_vline, self._cross_hline, self._cross_left,
                     self._cross_right, self._cross_xlabel, self._readout):
            item.hide()
        if was_active:
            self._place_texts()      # 光标离开后把口径说明文字（note）放回来

    def _place_cross_labels(self):
        """十字光标的三个读数：左右值标签贴视口边界、日期标签贴 x 轴上方。

        视图变化（缩放/平移/重绘）时也会被调到，所以标签不会漂到框外。

        """
        if self._cross_y is None:
            return
        try:
            vr = self.getPlotItem().vb.viewRect()
        except Exception:
            return
        self._cross_left.setPos(vr.left(), self._cross_y)
        self._cross_right.setPos(vr.right(), self._cross_y)
        if self._cross_x is None:
            return
        # ⚠ viewRect() 的 top()/bottom() 是「反的」（pyqtgraph 用数据坐标构造 QRectF，
        # 数值小的 y 在 top、大的在 bottom），所以「贴下沿」必须用显式的 vmin，
        # 直接用 vr.bottom() 会把标签画到图上方的画面之外（此前日期看不见就这原因）。
        vmin = min(vr.top(), vr.bottom())
        # 日期标签贴在竖线正下方：靠左右边界时翻转锚点，免得被视口裁掉
        # 边距按视口宽度 10% 取（约等于标签半宽），否则最右侧交易日会贴边被裁掉
        edge = vr.width() * 0.10
        if self._cross_x <= vr.left() + edge:
            self._cross_xlabel.setAnchor((0, 1))
            x = vr.left() + edge
        elif self._cross_x >= vr.right() - edge:
            self._cross_xlabel.setAnchor((1, 1))
            x = vr.right() - edge
        else:
            self._cross_xlabel.setAnchor((0.5, 1))
            x = self._cross_x
        self._cross_xlabel.setPos(x, vmin + vr.height() * 0.02)
        self._cross_xlabel.show()

    def _on_scene_mouse(self, evt):
        """SignalProxy 回调：evt 是 (pos, ...) 元组（rateLimit=60）。"""
        try:
            self._last_mouse = evt[0] if evt else None
        except Exception:
            self._last_mouse = None
        if evt is None or not self._dates:
            self._hide_cross()
            return
        pos = evt[0]
        vb = self.getPlotItem().vb
        if not vb.sceneBoundingRect().contains(pos):
            self._hide_cross()
            return
        pt = vb.mapSceneToView(pos)
        ix = max(0, min(len(self._dates) - 1, int(round(pt.x()))))
        y = float(pt.y())
        self._cross_x = float(ix)
        self._cross_dates = tuple(self._dates)
        self._cross_y = y
        self._cross_xlabel.setText(self._fmt_md(self._dates[ix]))  # 贴轴日期（月.日）
        self._cross_vline.setPos(float(ix))       # 竖线吸附到最近交易日
        self._cross_vline.show()
        self._cross_hline.setPos(y)               # 横线自由跟随鼠标
        self._cross_hline.show()
        vr = vb.viewRect()
        self._cross_left.setText(self._fmt_value(y, self._left_fmt))
        self._cross_left.setPos(vr.left(), y)
        self._cross_left.show()
        # 横线落在左轴坐标里，右轴的值要用右轴 ViewBox 单独换算
        if self._spec.get("right_curves") and self._right_vb.isVisible():
            ry = float(self._right_vb.mapSceneToView(pos).y())
            self._cross_right.setText(self._fmt_value(ry, self._right_fmt))
            self._cross_right.setPos(vr.right(), y)
            self._cross_right.show()
        else:
            self._cross_right.hide()
        lines = [self._fmt_md(self._dates[ix])]
        for name, ys, fmt in self._readout_curves:
            val = float(ys[ix]) if ix < ys.size else float("nan")
            # 按各自小数位显示：家数不再出现「31.0」这种小数
            lines.append(f"{name} {self._fmt_value(val, fmt)}")
        self._readout.setText("\n".join(lines))
        # 读数块贴在「上沿」内侧：viewRect 的 top()/bottom() 是反的，
        # 上沿要用显式 vmax，否则整块画到画面之外（看不见）。
        vmax = max(vr.top(), vr.bottom())
        self._readout.setPos(vr.left() + vr.width() * 0.012,
                             vmax - vr.height() * 0.02)
        self._readout.show()
        # 统一走 _place_texts：顺带把下沿的口径说明藏起来，避免和日期标签叠字
        self._place_texts()

    def leaveEvent(self, event):
        self._hide_cross()
        super().leaveEvent(event)
