# -*- coding: utf-8 -*-
"""K线图组件 — 仿 V3.2 风格: 十字星+空心阳/实心阴 + 鼠标悬停HUD + 十字线。"""
from datetime import datetime

import numpy as np
import pandas as pd
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLabel, QSizePolicy
from PyQt5.QtCore import Qt, QPointF, QLineF, QRectF, QTimer, QSettings, pyqtSignal
from PyQt5.QtGui import QPainter, QPicture, QPen, QColor, QBrush, QFont
from ui.utils import scaled_size, fs
from ui.settings_schema import get_setting
from engine.app_settings import INI_FORMAT, INI_PATH
import pyqtgraph as pg
from pyqtgraph import QtCore as pgQtCore

_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


class CandlestickItem(pg.GraphicsObject):
    """高性能蜡烛图 — QPicture 预渲染，支持十字星/空心阳/实心阴。"""

    def __init__(self):
        super().__init__()
        self._picture = QPicture()
        self._data = None
        self._x_min = 0
        self._x_max = 0
        self._y_min = 0.0
        self._y_max = 0.0

    def set_data(self, df: pd.DataFrame, marker_dates: list = None, x_col: str = None,
                 open_date: str = None):
        """open_date：若末根的日期与之相同，该根按「未收盘」虚线空心样式绘制。"""
        self._data = df.reset_index(drop=True)
        self._marker_dates = marker_dates or []
        self._x_col = x_col
        self._open_date = open_date
        self._render()
        self.informViewBoundsChanged()

    def _render(self):
        if self._data is None or self._data.empty:
            return
        df = self._data
        n = len(df)
        pic = QPicture()
        p = QPainter(pic)
        p.setRenderHint(QPainter.Antialiasing, False)

        opens = df["open"].values
        highs = df["high"].values
        lows = df["low"].values
        closes = df["close"].values
        if getattr(self, "_x_col", None) and self._x_col in df.columns:
            xs = df[self._x_col].to_numpy(dtype=np.float64)
        else:
            xs = np.arange(n, dtype=np.float64)
        is_up = closes >= opens
        w = max(0.3, min(0.45, 200.0 / max(n, 1)))

        red = QColor("#f85149")
        green = QColor("#3fb950")
        white = QColor("#ffffff")

        # 「当日未收盘」仅可能是最后一根：整根改用虚线空心，一眼区分已收盘 K 线
        open_idx = -1
        od = getattr(self, "_open_date", None)
        if od and "date" in df.columns and n:
            try:
                if str(df["date"].iloc[-1])[-8:] == str(od)[-8:]:
                    open_idx = n - 1
            except Exception:
                open_idx = -1

        # 批量画：原来每根 K 线都 setPen/setBrush/drawLine 一次，2900 根要 ~40ms。
        # 先按颜色/画法把线、矩形分组，最后用 drawLines/drawRects 一次性提交给
        # QPainter——画面完全一致，Python 调用次数从 ~1.4 万降到十几次。
        red_lines = []
        white_lines = []
        green_wicks = []
        green_rects = []
        for i in range(n):
            if i == open_idx:
                continue
            x = float(xs[i])
            o = float(opens[i]); h = float(highs[i])
            l = float(lows[i]); c = float(closes[i])
            body_top = max(o, c)
            body_bottom = min(o, c)
            body_h = max(body_top - body_bottom, h * 0.001)
            x_left = x - w
            x_right = x + w
            price = (o + c) / 2.0
            is_doji = abs(c - o) < h * 0.0005
            has_wick = (h > body_top + h * 0.001) or (l < body_bottom - h * 0.001)

            if is_doji:
                if has_wick:
                    white_lines.append(QLineF(x, l, x, h))
                    white_lines.append(QLineF(x_left, price, x_right, price))
                else:
                    white_lines.append(QLineF(x_left, price, x_right, price))
            elif is_up[i]:
                if h > body_top + h * 0.001:
                    red_lines.append(QLineF(x, body_top, x, h))
                if l < body_bottom - h * 0.001:
                    red_lines.append(QLineF(x, l, x, body_bottom))
                red_lines.extend((
                    QLineF(x_left, body_bottom, x_right, body_bottom),
                    QLineF(x_left, body_top, x_right, body_top),
                    QLineF(x_left, body_bottom, x_left, body_top),
                    QLineF(x_right, body_bottom, x_right, body_top),
                ))
            else:
                green_wicks.append(QLineF(x, l, x, h))
                green_rects.append(QRectF(x_left, body_bottom, w * 2, body_h))

        def _cosmetic_pen(color, style=None):
            pen = QPen(color, 1)
            pen.setCosmetic(True)
            if style is not None:
                pen.setStyle(style)
            return pen

        if red_lines:
            p.setPen(_cosmetic_pen(red))
            p.setBrush(Qt.NoBrush)
            p.drawLines(red_lines)
        if white_lines:
            p.setPen(_cosmetic_pen(white))
            p.setBrush(Qt.NoBrush)
            p.drawLines(white_lines)
        if green_wicks:
            p.setPen(_cosmetic_pen(green))
            p.setBrush(Qt.NoBrush)
            p.drawLines(green_wicks)
        if green_rects:
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(green))
            p.drawRects(green_rects)

        if open_idx >= 0:
            i = open_idx
            x = float(xs[i])
            o = float(opens[i]); h = float(highs[i])
            l = float(lows[i]); c = float(closes[i])
            body_top = max(o, c)
            body_bottom = min(o, c)
            body_h = max(body_top - body_bottom, h * 0.001)
            x_left = x - w
            x_right = x + w
            is_doji = abs(c - o) < h * 0.0005
            color = white if is_doji else (red if is_up[i] else green)
            p.setPen(_cosmetic_pen(color, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            if h > body_top + h * 0.001:
                p.drawLine(QPointF(x, body_top), QPointF(x, h))
            if l < body_bottom - h * 0.001:
                p.drawLine(QPointF(x, l), QPointF(x, body_bottom))
            if body_h > h * 0.0012:
                p.drawRect(QRectF(x_left, body_bottom, w * 2, body_h))
            else:
                price = (o + c) / 2.0
                p.drawLine(QPointF(x_left, price), QPointF(x_right, price))

        # ── 画 "U" 标记 ──
        if self._marker_dates:
            marker_font = QFont("Arial", scaled_size(9), QFont.Bold)
            p.setFont(marker_font)
            p.setPen(QColor("#f85149"))
            p.setBrush(Qt.NoBrush)
            # Build date→index map
            date_map = {}
            if "date" in df.columns:
                df_dates = df["date"].astype(str).values
                for ii in range(len(df_dates)):
                    date_map[df_dates[ii]] = ii
            for md in self._marker_dates:
                if md in date_map:
                    mi = date_map[md]
                    my = highs[mi]
                    # Draw "U" centered above the high
                    # Use fixed pixel-like offset: 2% of price range above high
                    y_range = self._y_max - self._y_min if self._y_max > self._y_min else 1.0
                    offset_y = y_range * 0.03
                    p.drawText(
                        QRectF(xs[mi] - w, my + offset_y, w * 2, offset_y * 2),
                        Qt.AlignHCenter | Qt.AlignTop,
                        "U"
                    )

        p.end()
        self._picture = pic
        self._x_min = float(xs.min())
        self._x_max = float(xs.max())
        self._y_min = float(lows.min())
        self._y_max = float(highs.max())

    def paint(self, painter, option, widget=None):
        painter.drawPicture(0, 0, self._picture)

    def boundingRect(self):
        return QRectF(
            self._x_min - 1, self._y_min * 0.995,
            self._x_max - self._x_min + 2, (self._y_max - self._y_min) * 1.01 + 1e-6)


class DateAxisItem(pg.AxisItem):
    """日期轴：X索引 → M/D格式。"""

    def __init__(self, dates: list, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._dates = dates
        self.setStyle(tickTextOffset=4)

    def tickStrings(self, values, scale, spacing):
        result = []
        for v in values:
            idx = int(round(v))
            if 0 <= idx < len(self._dates):
                try:
                    dt = pd.to_datetime(self._dates[idx])
                    result.append(dt.strftime("%m/%d"))
                except Exception:
                    result.append("")
            else:
                result.append("")
        return result


class CompactLeftAxis(pg.AxisItem):
    """左侧刻度轴（价格 / 成交量）：预留宽度收窄为原来的一半。

    先前把轴宽写死成 92（130% 字号下约 119px），远大于刻度文字实际所需，
    绘图区左侧因此空出一大块。这里改为「半宽」与 pyqtgraph 自动宽度取较大值：
    常见两三位数价格正好是半宽；四位数高价股（如贵州茅台）自动放宽——因为
    pyqtgraph 放不下时会整条跳过刻度文字而不是裁切，宁可略宽也不能丢刻度。

    K 线与成交量两根轴必须等宽，否则两图会左右错位，故用 peer 互相对齐。
    """

    HALF_WIDTH = 46          # 原固定值 92 的一半（基值，随 font_scale 缩放）
    peer = None              # 需要等宽对齐的另一根左轴

    def _needed_width(self) -> int:
        """让 pyqtgraph 按当前刻度文字算出「刚好放得下」的宽度。"""
        fixed = self.fixedWidth
        self.fixedWidth = None
        try:
            super()._updateWidth()
            return int(self.maximumWidth())
        finally:
            self.fixedWidth = fixed

    def _apply_width(self, width: int) -> None:
        self.fixedWidth = width
        super()._updateWidth()

    def _updateWidth(self):
        need = self._needed_width()
        if self.peer is not None:
            need = max(need, self.peer._needed_width())
        width = max(scaled_size(self.HALF_WIDTH), need)
        self._apply_width(width)
        if self.peer is not None:
            self.peer._apply_width(width)


class KLineWidget(QWidget):
    """K线图面板：信息栏 + 悬停HUD + K线 + 成交量 + 十字线。"""

    _FONT = QFont("Microsoft YaHei", 9)
    sig_double_clicked = pyqtSignal(str, str, str)  # code, name, date YYYYMMDD
    sig_need_more = pyqtSignal()                    # 「显示根数=全部」滚到最左：要更早 800 根

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: #0d1117;")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self._df = None
        self._code = ""
        self._name = ""
        self._dates = []
        self._n = 0
        self._np_o = self._np_h = self._np_l = self._np_c = self._np_vol = self._np_amt = self._np_pc = np.array([])
        self._focus_date = ""
        self._tag = ""
        self._signal_date = ""
        self._markers = []
        self._candle_item = None
        self._vol_item = None
        self._focus_band = None
        self._settings = QSettings(INI_PATH, INI_FORMAT)
        self._save_view_timer = QTimer()
        self._save_view_timer.setSingleShot(True)
        self._save_view_timer.setInterval(500)
        self._save_view_timer.timeout.connect(self._do_save_range)

        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 信息+HUD 合并行（大字）
        self._hud_label = QLabel("点击结果查看 K 线")
        self._hud_label.setStyleSheet(
            "background:#161b22; color:#8b949e; font-family:'Microsoft YaHei';"
            f"font-size:{fs(18)}px; padding:5px 10px; min-height:{scaled_size(28)}px;"
            "border-bottom:1px solid #21262d;"
        )
        self._hud_label.setTextFormat(Qt.RichText)
        self._hud_label.setMinimumHeight(scaled_size(32))
        self._hud_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        layout.addWidget(self._hud_label)

        # K线图（刻度字号与中栏股票表 18px 对齐）
        self._date_axis_k = DateAxisItem([], orientation="bottom")
        self._left_axis_k = CompactLeftAxis(orientation="left")
        self._plot_k = pg.PlotWidget(
            axisItems={"bottom": self._date_axis_k, "left": self._left_axis_k},
            background="#0d1117")
        self._plot_k.setMenuEnabled(False)
        self._plot_k.showGrid(x=True, y=True, alpha=0.12)
        self._plot_k.getAxis("left").setTextPen(pg.mkPen("#8b949e"))
        self._plot_k.getAxis("left").setWidth()
        self._plot_k.getAxis("bottom").setTextPen(pg.mkPen("#8b949e"))
        self._plot_k.getAxis("bottom").setStyle(showValues=False)
        self._plot_k.setLabel("left", "价格", color="#8b949e", size=f"{fs(14)}pt")
        axis_font = QFont("Microsoft YaHei")
        axis_font.setPixelSize(fs(18))
        self._plot_k.getAxis("left").setStyle(tickFont=axis_font)
        self._date_axis_k.setStyle(tickFont=axis_font)
        self._plot_k.getViewBox().setDefaultPadding(0.02)
        layout.addWidget(self._plot_k, 3)

        # Volume
        self._date_axis_vol = DateAxisItem([], orientation="bottom")
        self._left_axis_vol = CompactLeftAxis(orientation="left")
        self._plot_vol = pg.PlotWidget(
            axisItems={"bottom": self._date_axis_vol, "left": self._left_axis_vol},
            background="#0d1117")
        self._plot_vol.setMenuEnabled(False)
        self._plot_vol.showGrid(x=True, y=True, alpha=0.12)
        vol_axis = self._plot_vol.getAxis("left")
        vol_axis.setTextPen(pg.mkPen("#8b949e"))
        vol_axis.setWidth()
        self._plot_vol.getAxis("bottom").setTextPen(pg.mkPen("#8b949e"))
        self._plot_vol.setLabel("left", "万手", color="#8b949e", size=f"{fs(14)}pt")
        self._plot_vol.setXLink(self._plot_k)
        self._vol_axis = vol_axis
        # 价格轴与量能轴等宽，否则 K 线与量柱会左右错位
        self._left_axis_k.peer = vol_axis
        vol_axis.peer = self._left_axis_k
        vol_axis._updateWidth()
        self._date_axis_vol.setStyle(tickFont=axis_font)
        vol_axis.setStyle(tickFont=axis_font)
        layout.addWidget(self._plot_vol, 1)
        # 十字线
        self._vline_k = pg.InfiniteLine(angle=90, pen=pg.mkPen("#8b949e88", width=1, style=pgQtCore.Qt.DashLine))
        self._hline_k = pg.InfiniteLine(angle=0, pen=pg.mkPen("#8b949e88", width=1, style=pgQtCore.Qt.DashLine))
        self._vline_vol = pg.InfiniteLine(angle=90, pen=pg.mkPen("#8b949e88", width=1, style=pgQtCore.Qt.DashLine))
        self._plot_k.addItem(self._vline_k, ignoreBounds=True)
        self._plot_k.addItem(self._hline_k, ignoreBounds=True)
        self._plot_vol.addItem(self._vline_vol, ignoreBounds=True)

        # MA + MP lines
        self._ma_lines = []
        self._ma_items = []
        self._ma_colors = ["#f0883e", "#58a6ff", "#bc8cff", "#3fb950", "#d2991d"]
        self._mp_line = pg.PlotDataItem(pen=pg.mkPen("#d2991d", width=1.2, style=pgQtCore.Qt.DashLine))
        self._plot_k.addItem(self._mp_line)

        # 浮动价格标签
        self._price_label = pg.TextItem("", anchor=(0, 0.5), color="#e6edf3")
        self._price_label.setFont(QFont("Arial", fs(14), QFont.Bold))
        self._plot_k.addItem(self._price_label, ignoreBounds=True)

        # 十字光标跟随鼠标
        self._plot_k.scene().sigMouseMoved.connect(self._on_mouse_moved)

        self._plot_k.getViewBox().sigRangeChanged.connect(self._on_range_changed)

    # ── 加载股票 ──
    def _find_date_index(self, date_str: str):
        """按归一化日期(YYYYMMDD，容忍 YYYY-MM-DD)在 self._dates 中定位，返回索引或 None。"""
        if not date_str:
            return None
        target = str(date_str).replace('-', '')[:8]
        for j, d in enumerate(self._dates):
            if str(d).replace('-', '')[:8] == target:
                return j
        return None

    # ── 指定交易日的十字光标（分时图切日时联动） ──
    def focus_day(self, date_str: str, center: bool = True) -> bool:
        """把十字虚线钉在某交易日：竖线在该日，横线在 (开盘+收盘)/2，并高亮该日。

        分时图里滚轮换日时由主窗口调用，让 K 线跟着指到同一天。
        """
        if self._df is None or self._n == 0:
            return False
        xi = self._find_date_index(str(date_str))
        if xi is None:
            return False
        price = (float(self._np_o[xi]) + float(self._np_c[xi])) / 2.0
        if not np.isfinite(price):
            return False
        self._vline_k.setPos(xi); self._vline_k.show()
        self._hline_k.setPos(price); self._hline_k.show()
        self._vline_vol.setPos(xi); self._vline_vol.show()
        self._show_focus_band(xi)
        self._focus_date = str(date_str)
        if center:
            self._ensure_index_visible(xi)
        return True

    def clear_focus(self) -> None:
        """收起 focus_day 画出来的十字线与高亮（关闭分时面板时用）。"""
        self._focus_date = ""
        band = getattr(self, "_focus_band", None)
        if band is not None:
            band.hide()
        self._vline_k.hide()
        self._hline_k.hide()
        self._vline_vol.hide()

    def _show_focus_band(self, xi: int) -> None:
        """该日高亮：改为当日K线中轴上的金色细虚线（不再用大面积黄色色带，避免太亮）。"""
        band = getattr(self, "_focus_band", None)
        try:
            if band is None:
                band = pg.InfiniteLine(
                    pos=xi, angle=90, movable=False,
                    pen=pg.mkPen((210, 153, 34, 170), width=1, style=pgQtCore.Qt.DashLine))
                band.setZValue(30)
                self._plot_k.addItem(band, ignoreBounds=True)
                self._focus_band = band
            else:
                band.setPos(xi)
                band.show()
        except Exception:
            pass

    def _ensure_index_visible(self, xi: int) -> None:
        """目标日不在当前视口里时，保持同样的缩放宽度把它挪进来（居中）。"""
        try:
            vb = self._plot_k.getViewBox()
            lo, hi = vb.viewRange()[0]
            if lo + 0.5 <= xi <= hi - 0.5:
                return
            width = max(10.0, float(hi) - float(lo))
            half = width / 2.0
            left = xi - half
            right = xi + half
            if left < -1.0:
                left, right = -1.0, -1.0 + width
            vb.setXRange(left, right, padding=0)
        except Exception:
            pass

    def set_loading(self, code: str, name: str):
        """显示加载态，避免点击后仍停留在上一只股票的旧图上。"""
        self._code = code or ""
        self._name = name or ""
        self.clear()
        self._hud_label.setText(
            f"<span style='color:#58a6ff;font-weight:bold;font-size:{fs(19)}px'>{self._code}</span>"
            f"&nbsp; <span style='color:#e6edf3;font-size:{fs(19)}px'>{self._name}</span>"
            f"&nbsp;&nbsp; <span style='color:#8b949e;font-size:{fs(17)}px'>| 正在加载 K 线...</span>"
        )

    def _today_live_date(self) -> str:
        """末根是否来自盘中实时合成：是则返回当日 YYYYMMDD（该根「未收盘」），否则空串。

        与合并口径同源（同一时间窗口 + 交易日判定），因此收盘后或维护完成后
        已落地的当日 K 线不会被误标成未收盘。
        """
        try:
            if not self._n or not self._dates:
                return ""
            last = str(self._dates[-1]).replace('-', '')
            from domain.calendar import is_trade_day
            from ui.kline_loader import RT_MERGE_WINDOW
            now = datetime.now()
            today = now.strftime("%Y%m%d")
            if last[:8] != today or not is_trade_day(now):
                return ""
            if not (RT_MERGE_WINDOW[0] <= now.strftime("%H:%M") <= RT_MERGE_WINDOW[1]):
                return ""
            return today
        except Exception:
            return ""

    def load_stock(self, code: str, name: str, df: pd.DataFrame, focus_date: str = "", tag: str = "", meta: dict = None, signal_date: str = ""):
        self._df = df
        self._code = code
        self._name = name
        self._focus_date = focus_date
        self._tag = tag
        self._signal_date = signal_date
        # 往前加载更多时仍可保留原来的 U/标记（show_meta 由主窗口传入）
        self._last_meta = meta

        self._hud_label.setText(
            f"<span style='color:#58a6ff;font-weight:bold;font-size:{fs(19)}px'>{code}</span>"
            f"&nbsp; <span style='color:#e6edf3;font-size:{fs(19)}px'>{name}</span>"
            f"&nbsp;&nbsp; <span style='color:#8b949e;font-size:{fs(17)}px'>| 移动鼠标查看行情</span>"
        )

        self._plot_k.clear()
        self._plot_vol.clear()
        self._markers = []
        self._limit_marker_dates = []
        # clear() 会移除十字线，重新添加
        self._plot_k.addItem(self._vline_k, ignoreBounds=True)
        self._plot_k.addItem(self._hline_k, ignoreBounds=True)
        self._plot_vol.addItem(self._vline_vol, ignoreBounds=True)

        if df is None or len(df) < 2:
            self._hud_label.setText(
            f"<span style='color:#58a6ff;font-weight:bold;font-size:{fs(19)}px'>{self._code}</span>"
            f"&nbsp; <span style='color:#e6edf3;font-size:{fs(19)}px'>{self._name}</span>"
            f"&nbsp;&nbsp; <span style='color:#8b949e;font-size:{fs(17)}px'>"
            f"| 无数据（本地未收录该股，或数据目录不可用）</span>"
        )
            return

        df = df.copy()  # 保留全部载入日线（最多 800 根），显示多少由「显示根数」决定
        self._n = len(df)

        # 日期
        self._dates = df["date"].tolist() if "date" in df.columns else list(range(self._n))
        self._date_axis_k._dates = self._dates
        self._date_axis_vol._dates = self._dates

        # numpy 数组（O(1) 悬停查询）
        self._np_o = df["open"].values.astype(np.float64)
        self._np_h = df["high"].values.astype(np.float64)
        self._np_l = df["low"].values.astype(np.float64)
        self._np_c = df["close"].values.astype(np.float64)
        self._np_vol = df["vol"].values.astype(np.float64) / 10000.0 if "vol" in df.columns else np.zeros(self._n)  # 转万手
        self._np_amt = df["amount"].values.astype(np.float64) if "amount" in df.columns else np.zeros(self._n)
        self._np_pc = np.full(self._n, np.nan)
        if "prev_close" in df.columns:
            self._np_pc = df["prev_close"].values.astype(np.float64)
        else:
            pc = np.roll(self._np_c, 1)
            pc[0] = np.nan
            self._np_pc = pc

        # 蜡烛图
        self._candle_item = CandlestickItem()
        candle = self._candle_item
        # 提取涨停日作为 U 标记
        marker_dates = []
        if meta and "limit_date" in meta and meta["limit_date"]:
            marker_dates.append(meta["limit_date"])
        candle.set_data(df, marker_dates, open_date=self._today_live_date())
        self._limit_marker_dates = list(marker_dates)
        self._plot_k.addItem(candle)

        # 成交量柱
        colors = ["#f85149" if self._np_c[i] >= self._np_o[i] else "#3fb950" for i in range(self._n)]
        self._vol_item = pg.BarGraphItem(
            x=list(range(self._n)), height=self._np_vol,
            width=0.6, brushes=colors)
        vol_bar = self._vol_item
        self._plot_vol.addItem(vol_bar)

        # block range signal during load to preserve user zoom
        vb = self._plot_k.getViewBox()
        try:
            vb.sigRangeChanged.disconnect(self._on_range_changed)
        except Exception:
            pass
        self._plot_k.autoRange()
        y_lo = float(self._np_l.min()) * 0.995
        y_hi = float(self._np_h.max()) * 1.01
        self._plot_k.setYRange(y_lo, y_hi, padding=0)
        vb.sigRangeChanged.connect(self._on_range_changed)

        self._plot_vol.autoRange()
        max_vol = self._np_vol.max()
        if max_vol > 0:
            self._plot_vol.setYRange(0, max_vol * 1.15, padding=0)

        # draw MA + MP lines
        ma_enabled = get_setting(self._settings, "ma_enabled")
        mp_enabled = get_setting(self._settings, "mp_enabled")
        ma_str = get_setting(self._settings, "ma_periods") or "5,10,20,60"
        try:
            periods = [int(x.strip()) for x in ma_str.split(",") if x.strip()]
        except Exception:
            periods = [5, 10, 20, 60]

        # clear old MA lines
        for item in self._ma_items:
            self._plot_k.removeItem(item)
        self._ma_items.clear()
        self._ma_lines.clear()

        if ma_enabled:
            for idx, period in enumerate(periods):
                if len(df) < period:
                    continue
                ma = df["close"].rolling(period).mean().values
                color = self._ma_colors[idx % len(self._ma_colors)]
                line = pg.PlotDataItem(
                    list(range(self._n)), ma,
                    pen=pg.mkPen(color, width=1.2)
                )
                self._plot_k.addItem(line)
                self._ma_items.append(line)
                self._ma_lines.append((period, line))

        # MP: midpoint line
        if mp_enabled and len(df) >= 1:
            mp_vals = (self._np_o + self._np_c) / 2.0
            self._mp_line.setData(
                list(range(self._n)), mp_vals,
                pen=pg.mkPen("#d2991d", width=1.2, style=pgQtCore.Qt.DashLine)
            )
        else:
            self._mp_line.clear()

        # 标记: 选出日 "P" + 信号日 "U"
        self._rebuild_signal_markers(y_lo, y_hi)

        # 重置十字线
        self._vline_k.hide(); self._hline_k.hide(); self._vline_vol.hide()
        self._price_label.setText("")
        _hint = "| 移动鼠标查看行情"
        if self._today_live_date():
            _hint = "| 当日未收盘（最后一根为盘中实时）"
        self._hud_label.setText(
            f"<span style='color:#58a6ff;font-weight:bold;font-size:{fs(19)}px'>{self._code}</span>"
            f"&nbsp; <span style='color:#e6edf3;font-size:{fs(19)}px'>{self._name}</span>"
            f"&nbsp;&nbsp; <span style='color:#8b949e;font-size:{fs(17)}px'>{_hint}</span>"
        )

        # 立即恢复上次的视图范围（相对偏移方案，跨股票通用）。
        # 不能等 50ms 再设范围：首帧会先按全历史 autoRange 画一遍（几千根），
        # 随后又跳回可视的几十根，用户看到的正是「闪一下 / 卡一下」。
        # 同一调用栈内设好范围，第一次 paint 就是最终视野。
        self._restore_view_range()

        # 双击日线 → 弹出分钟走势（幂等挂载）
        try:
            self._plot_k.scene().sigMouseClicked.disconnect(self._on_scene_double_click)
        except Exception:
            pass
        self._plot_k.scene().sigMouseClicked.connect(self._on_scene_double_click)

    def _rebuild_signal_markers(self, y_lo, y_hi):
        """重绘 U/P 标记；只移除旧 TextItem，不清空 K 线/成交量。"""
        for m in self._markers:
            try:
                self._plot_k.removeItem(m)
            except Exception:
                pass
        self._markers = []
        if self._df is None or self._n == 0:
            return y_lo, y_hi

        y_range = float(self._np_h.max()) - float(self._np_l.min())
        y_off = y_range * 0.03
        m_font = QFont("Arial Black", scaled_size(11), QFont.Bold)
        focus_idx = self._find_date_index(self._focus_date)

        if focus_idx is not None:
            high_p = float(self._np_h[focus_idx])
            mp = pg.TextItem("P", color="#FF2D2D", anchor=(0.5, 1.0))
            mp.setFont(m_font)
            mp.setPos(focus_idx, high_p + y_off)
            self._plot_k.addItem(mp)
            self._markers.append(mp)

        sig_idx = None
        signal_date = getattr(self, "_signal_date", "")
        if signal_date:
            sig_idx = self._find_date_index(signal_date)
        elif self._tag and focus_idx is not None:
            import re
            m = re.match(r'(\d+)', self._tag)
            if m:
                cand = focus_idx - int(m.group(1))
                if cand >= 0:
                    sig_idx = cand
        if sig_idx is not None and 0 <= sig_idx < self._n:
            high_u = float(self._np_h[sig_idx])
            mu = pg.TextItem("U", color="#3B82F6", anchor=(0.5, 1.0))
            mu.setFont(m_font)
            mu.setPos(sig_idx, high_u + y_off)
            self._plot_k.addItem(mu)
            self._markers.append(mu)

        y_lo2, y_hi2 = self._marker_safe_y_range(y_lo, y_hi)
        if y_hi2 > y_hi:
            self._plot_k.setYRange(y_lo2, y_hi2, padding=0)
        return y_lo2, y_hi2

    def _update_ma_mp(self, df):
        """增量更新均线与中点线，不触碰蜡烛和成交量对象。"""
        ma_enabled = get_setting(self._settings, "ma_enabled")
        mp_enabled = get_setting(self._settings, "mp_enabled")
        ma_str = get_setting(self._settings, "ma_periods") or "5,10,20,60"
        try:
            periods = [int(x.strip()) for x in ma_str.split(",") if x.strip()]
        except Exception:
            periods = [5, 10, 20, 60]

        for item in self._ma_items:
            try:
                self._plot_k.removeItem(item)
            except Exception:
                pass
        self._ma_items.clear()
        self._ma_lines.clear()

        if ma_enabled:
            for idx, period in enumerate(periods):
                if len(df) < period:
                    continue
                ma = df["close"].rolling(period).mean().values
                color = self._ma_colors[idx % len(self._ma_colors)]
                line = pg.PlotDataItem(
                    list(range(self._n)), ma,
                    pen=pg.mkPen(color, width=1.2)
                )
                self._plot_k.addItem(line)
                self._ma_items.append(line)
                self._ma_lines.append((period, line))

        if mp_enabled and len(df) >= 1:
            mp_vals = (self._np_o + self._np_c) / 2.0
            self._mp_line.setData(
                list(range(self._n)), mp_vals,
                pen=pg.mkPen("#d2991d", width=1.2, style=pgQtCore.Qt.DashLine)
            )
        else:
            self._mp_line.clear()

    def update_realtime(self, code: str, name: str, df: pd.DataFrame):
        """盘中实时结果增量更新：不 clear、不清屏，保留当前 X 轴视图。"""
        if self._code != code or self._name != name or df is None or len(df) < 2:
            return
        self._df = df
        df_all = df.copy()  # 全量渲染（不再截断到 200 根）
        self._n = len(df_all)
        self._dates = df_all["date"].tolist() if "date" in df_all.columns else list(range(self._n))
        self._date_axis_k._dates = self._dates
        self._date_axis_vol._dates = self._dates
        self._np_o = df_all["open"].values.astype(np.float64)
        self._np_h = df_all["high"].values.astype(np.float64)
        self._np_l = df_all["low"].values.astype(np.float64)
        self._np_c = df_all["close"].values.astype(np.float64)
        self._np_vol = df_all["vol"].values.astype(np.float64) / 10000.0 if "vol" in df_all.columns else np.zeros(self._n)
        self._np_amt = df_all["amount"].values.astype(np.float64) if "amount" in df_all.columns else np.zeros(self._n)
        if "prev_close" in df_all.columns:
            self._np_pc = df_all["prev_close"].values.astype(np.float64)
        else:
            pc = np.roll(self._np_c, 1)
            pc[0] = np.nan
            self._np_pc = pc

        marker_dates = list(getattr(self, "_limit_marker_dates", []))
        if self._candle_item is None:
            self._candle_item = CandlestickItem()
            self._plot_k.addItem(self._candle_item)
        self._candle_item.set_data(df_all, marker_dates, open_date=self._today_live_date())

        colors = ["#f85149" if self._np_c[i] >= self._np_o[i] else "#3fb950" for i in range(self._n)]
        if self._vol_item is None:
            self._vol_item = pg.BarGraphItem(
                x=list(range(self._n)), height=self._np_vol,
                width=0.6, brushes=colors)
            self._plot_vol.addItem(self._vol_item)
        else:
            self._vol_item.setOpts(
                x=list(range(self._n)), height=self._np_vol,
                width=0.6, brushes=colors)

        self._update_ma_mp(df_all)

        try:
            x0, x1 = self._plot_k.getViewBox().viewRange()[0]
            i0 = max(0, int(x0) - 1)
            i1 = min(self._n, int(x1) + 2)
            if i1 <= i0:
                i0, i1 = 0, self._n
            y_lo = float(self._np_l[i0:i1].min()) * 0.995
            y_hi = float(self._np_h[i0:i1].max()) * 1.01
        except Exception:
            y_lo = float(self._np_l.min()) * 0.995
            y_hi = float(self._np_h.max()) * 1.01
        self._rebuild_signal_markers(y_lo, y_hi)
        self._rescale_vol_axis()

    def _on_scene_double_click(self, ev):
        try:
            if self._df is None or self._code is None:
                return
            if not ev.double():
                return
            pos = self._plot_k.getViewBox().mapSceneToView(ev.scenePos())
            idx = int(round(pos.x()))
            if 0 <= idx < self._n:
                date = str(self._dates[idx]).replace("-", "")[:8]
                self.sig_double_clicked.emit(self._code, self._name or "", date)
        except Exception:
            pass

    def _rescale_vol_axis(self):
        """量能轴随当前可见 K 线窗口自适应：可见区内最高量柱≈图上沿 15% 处。

        边界：可见窗口下标夹取到 [0, n]；窗口为空、量能全 0 或异常时不改量程。
        """
        if self._df is None or self._n <= 0 or len(self._np_vol) == 0:
            return
        try:
            x0, x1 = self._plot_k.getViewBox().viewRange()[0]
            i0 = max(0, int(x0))
            i1 = min(self._n, int(x1) + 1)
            if i1 <= i0:
                i0, i1 = 0, self._n
            peak = float(self._np_vol[i0:i1].max())
        except Exception:
            peak = float(self._np_vol.max()) if self._n else 0.0
        if not np.isfinite(peak) or peak <= 0.0:
            return
        self._plot_vol.setYRange(0.0, peak * 1.15, padding=0)

    # ── 视图范围保存（定时器，500ms 去抖）──
    def _on_range_changed(self):
        """K线图视图变化时延迟保存 X 轴范围；「全部」接近最左时请求更早一批。"""
        self._save_view_timer.start()
        try:
            # 目的：显示根数=全部 时每次只加载 800 根，往左翻到边界再取更早 800 根；
            # 不一次读整只股票全部历史，低配机也不会为所有股票预载历史。
            if self._view_bars_setting() == 0.0 and self._n > 0:
                x0 = self._plot_k.getViewBox().viewRange()[0][0]
                if x0 <= 30:
                    self.sig_need_more.emit()
        except Exception:
            pass

    def _do_save_range(self):
        """保存相对视图位置（距末尾的偏移量），跨股票通用"""
        if self._df is None or self._n == 0:
            return
        try:
            x_range = self._plot_k.getViewBox().viewRange()[0]
            offset_from_end = self._n - x_range[0]
            visible_bars = x_range[1] - x_range[0]
            self._settings.setValue("kline_view_offset", offset_from_end)
            self._settings.setValue("kline_view_visible", visible_bars)
            self._rescale_vol_axis()
        except Exception:
            pass

    def _view_bars_setting(self):
        """「显示根数」设置：返回要显示的根数；0=全部；None=沿用上次缩放（默认行为）。"""
        raw = str(get_setting(self._settings, "kline_view_bars") or "").strip()
        if not raw or raw == "默认":
            return None
        if raw == "全部":
            return 0.0
        try:
            val = float(raw)
        except Exception:
            return None
        return val if val > 0 else None

    def _restore_view_range(self):
        """用相对偏移量恢复视图范围，并重新计算Y轴"""
        try:
            bars = self._view_bars_setting()
            if bars is None or bars <= 0:
                # 「默认」与「全部」：沿用上次缩放（跨股票记忆）。
                # 「全部」只影响数据载入量（载入全量），不铺开所有 K 线。
                offset = self._settings.value("kline_view_offset", None)
                visible = self._settings.value("kline_view_visible", None)
                if offset is None or visible is None:
                    # no history: default to last 80 bars
                    visible = min(80.0, float(self._n))
                    offset = visible
                else:
                    offset = float(offset)
                    visible = float(visible)
            else:
                # 「100/200/500」显式配置：打开时定位到最新 N 根
                visible = min(bars, float(self._n))
                offset = visible
            view_start = max(0, self._n - offset)
            view_end = min(view_start + visible, self._n + 14.5)
            if view_end > view_start + 5:
                self._plot_k.setXRange(view_start - 0.5, view_end, padding=0)
                y_lo = float(self._np_l[int(view_start):int(view_end)+1].min()) * 0.995
                y_hi = float(self._np_h[int(view_start):int(view_end)+1].max()) * 1.01
                y_lo, y_hi = self._marker_safe_y_range(y_lo, y_hi)
                self._plot_k.setYRange(y_lo, y_hi, padding=0)
                self._rescale_vol_axis()
        except Exception:
            pass

    def _marker_safe_y_range(self, y_lo, y_hi):
        """扩充顶部留白，保证 U/P 标记文本（及涨停日 U）完整显示不被裁切。"""
        tops = [float(m.pos().y()) for m in getattr(self, "_markers", [])]
        lims = getattr(self, "_limit_marker_dates", None)
        if lims:
            try:
                full_range = float(self._np_h.max()) - float(self._np_l.min())
                for md in lims:
                    idx = self._find_date_index(md)
                    if idx is not None:
                        tops.append(float(self._np_h[idx]) + full_range * 0.03)
            except Exception:
                pass
        if not tops:
            return y_lo, y_hi
        top = max(tops)
        head = (y_hi - y_lo) * 0.04
        if top + head > y_hi:
            y_hi = top + head * 2  # 顶部边界高于标记锚点，并留 2 倍字高余量
        return y_lo, y_hi

    # ── 鼠标悬停 ──
    def _on_mouse_moved(self, pos):
        if self._df is None or self._n == 0:
            return
        vb = self._plot_k.getViewBox()
        dp = vb.mapSceneToView(pos)
        xi = int(round(dp.x()))
        if not (0 <= xi < self._n):
            return

        self._vline_k.setPos(xi); self._vline_k.show()
        self._hline_k.setPos(dp.y()); self._hline_k.show()
        self._vline_vol.setPos(xi); self._vline_vol.show()

        o = float(self._np_o[xi])
        h = float(self._np_h[xi])
        l = float(self._np_l[xi])
        c = float(self._np_c[xi])
        vol = float(self._np_vol[xi])
        amt = float(self._np_amt[xi])
        pc = float(self._np_pc[xi])

        # 价格标签（右侧）
        self._price_label.setText(f" {c:.2f} ")
        self._price_label.setPos(vb.viewRange()[0][1], c)

        # 涨跌
        if not np.isnan(pc) and pc > 0:
            chg = (c / pc - 1) * 100
            chg_str = f"{chg:+.2f}%"
            amp_str = f"{(h - l) / pc * 100:.2f}%"
            cc = "#f85149" if chg >= 0 else "#3fb950"
        else:
            chg_str = amp_str = "--"
            cc = "#8b949e"

        # vol 已经是万手单位
        v_str = (f"{vol/1e4:.2f}亿手" if vol >= 1e4
                 else f"{vol:.1f}万手" if vol >= 1
                 else f"{vol*10000:.0f}手")
        amt_str = (f"{amt/1e8:.2f}亿" if amt >= 1e8
                   else f"{amt/1e4:.2f}万" if amt >= 1e4
                   else f"{amt:.0f}元")

        d_str = str(self._dates[xi]) if xi < len(self._dates) else ""
        try:
            wd = _WEEKDAY_CN[pd.Timestamp(d_str).weekday()]
        except Exception:
            wd = ""

        live_tag = ""
        if xi == self._n - 1 and self._today_live_date():
            live_tag = (f"&nbsp;<span style='color:#d2991d;font-size:{fs(17)}px'>"
                        "[当日未收盘]</span>")

        self._hud_label.setText(
            f"<span style='color:#58a6ff;font-weight:bold;font-size:{fs(19)}px'>{self._code}</span>"
            f"&nbsp; <span style='color:#e6edf3;font-size:{fs(19)}px'>{self._name}</span>"
            f"&nbsp;&nbsp;"
            f"<span style='color:#d2991d;font-size:{fs(18)}px'><b>{d_str} {wd}</b></span>"
            f"{live_tag}"
            f"&nbsp;&nbsp;"
            f"<span style='color:#8b949e'>开</span><b>{o:.2f}</b>&nbsp;"
            f"<span style='color:#8b949e'>收</span><b style='color:{cc}'>{c:.2f}</b>&nbsp;"
            f"<span style='color:#8b949e'>高</span><b style='color:#f85149'>{h:.2f}</b>&nbsp;"
            f"<span style='color:#8b949e'>低</span><b style='color:#3fb950'>{l:.2f}</b>&nbsp;&nbsp;"
            f"<span style='color:#8b949e'>涨幅</span><b style='color:{cc}'>{chg_str}</b>&nbsp;"
            f"<span style='color:#8b949e'>振幅</span>{amp_str}&nbsp;&nbsp;"
            f"<span style='color:#8b949e'>量</span>{v_str}&nbsp;"
            f"<span style='color:#8b949e'>额</span>{amt_str}"
        )

    def clear(self):
        self._plot_k.clear()
        self._plot_vol.clear()
        self._markers = []
        self._limit_marker_dates = []
        self._focus_band = None          # clear() 已连带移除，重建时再懒创建
        self._focus_date = ""
        # clear() 会移除十字线，重新添加
        self._plot_k.addItem(self._vline_k, ignoreBounds=True)
        self._plot_k.addItem(self._hline_k, ignoreBounds=True)
        self._plot_vol.addItem(self._vline_vol, ignoreBounds=True)
        self._df = None
        self._hud_label.setText(
            f"<span style='color:#58a6ff;font-weight:bold;font-size:{fs(19)}px'>{self._code}</span>"
            f"&nbsp; <span style='color:#e6edf3;font-size:{fs(19)}px'>{self._name}</span>"
            f"&nbsp;&nbsp; <span style='color:#8b949e;font-size:{fs(17)}px'>| 移动鼠标查看行情</span>"
        )
