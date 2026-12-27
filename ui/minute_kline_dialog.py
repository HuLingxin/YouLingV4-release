# -*- coding: utf-8 -*-
"""Embeddable minute chart panel (1m / 15m) with session stitching, volume and time axis."""
import math

import numpy as np
import pandas as pd
import pyqtgraph as pg
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QPushButton

from ui.kline_widget import CandlestickItem
from ui.utils import disable_scroll_on_selectors, fs, scaled_size


_MORNING_END = 11 * 60 + 30
_AFTERNOON_START = 13 * 60
_LUNCH_BOUNDARY = 120.5
_MAX_BASELINE_DEVIATION = 0.21

class PriceAxisItem(pg.AxisItem):
    """Right-side price axis: tick values are percent, labels are price."""
    def __init__(self, orientation="right", base_close=0.0):
        super().__init__(orientation=orientation)
        self._base_close = base_close

    def set_base_close(self, base_close):
        self._base_close = base_close

    def tickStrings(self, values, scale, spacing):
        if self._base_close <= 0:
            return ["" for _ in values]
        return [f"{self._base_close * (1.0 + float(v) / 100.0):.2f}" for v in values]



class MinuteKlinePanel(QWidget):
    """Minute chart panel with lunch session stitching, time axis, price and volume."""

    sig_close = pyqtSignal()

    def __init__(self, code, name, date_str, provider, adjust_mode="qfq", baseline_close=None, price_scale=1.0, parent=None, embedded=False, is_dark=True):
        super().__init__(parent)
        self._code = code
        self._name = name or ""
        self._date_str = date_str
        self._provider = provider
        self._adjust_mode = adjust_mode
        self._baseline_close = baseline_close
        self._price_scale = self._normalize_price_scale(price_scale)
        self._embedded = embedded
        self._is_dark = bool(is_dark)
        self._external_frames = {}
        self.setWindowTitle(f"{self._name} {code} {date_str} 分钟走势")
        self._build_ui()
        self._reload()

    def _palette(self):
        if self._is_dark:
            return {"bg": "#0d1117", "axis": "#8b949e", "grid_alpha": 0.12}
        return {"bg": "#ffffff", "axis": "#57606a", "grid_alpha": 0.14}

    def apply_theme(self, is_dark):
        self._is_dark = bool(is_dark)
        pal = self._palette()
        self._plot_price.setBackground(pal["bg"])
        self._plot_vol.setBackground(pal["bg"])
        self._plot_price.showGrid(x=True, y=True, alpha=pal["grid_alpha"])
        self._plot_vol.showGrid(x=True, y=True, alpha=pal["grid_alpha"])
        self._plot_price.setLabel("left", "涨跌幅%", color=pal["axis"], size=f"{fs(14)}pt")
        self._plot_price.setLabel("right", "价格", color=pal["axis"], size=f"{fs(14)}pt")
        self._plot_vol.setLabel("left", "手", color=pal["axis"], size=f"{fs(14)}pt")
        self._plot_price.getAxis("left").setTextPen(pg.mkPen(pal["axis"]))
        self._price_axis.setTextPen(pg.mkPen(pal["axis"]))
        self._plot_vol.getAxis("left").setTextPen(pg.mkPen(pal["axis"]))
        self._time_axis.setTextPen(pg.mkPen(pal["axis"]))
        self._hint.setStyleSheet(f"color: {pal['axis']}; font-size: {fs(14)}px; padding: 3px;")
        if self._code:
            self._reload()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        pal = self._palette()

        header = QWidget()
        top = QHBoxLayout(header)
        top.setContentsMargins(6, 4, 6, 4)
        top.addWidget(QLabel("周期:"))
        self._period_combo = QComboBox()
        self._period_combo.addItems(["1 分", "15 分"])
        top.addWidget(self._period_combo)
        top.addStretch()
        self._close_btn = QPushButton("返回日志")
        self._close_btn.clicked.connect(self.sig_close.emit)
        top.addWidget(self._close_btn)
        if self._embedded:
            header.hide()
        self._header_widget = header
        lay.addWidget(header)

        axis_font = QFont("Microsoft YaHei")
        axis_font.setPixelSize(fs(18))

        self._plot_price = pg.PlotWidget(background=pal["bg"])
        self._plot_price.setMenuEnabled(False)
        self._plot_price.showGrid(x=True, y=True, alpha=pal["grid_alpha"])
        self._plot_price.setLabel("left", "涨跌幅%", color=pal["axis"], size=f"{fs(14)}pt")
        self._plot_price.getAxis("left").setTextPen(pg.mkPen(pal["axis"]))
        self._plot_price.getAxis("left").setWidth(scaled_size(88))
        self._plot_price.getAxis("left").setStyle(tickFont=axis_font)
        self._plot_price.getAxis("bottom").setStyle(showValues=False)
        self._price_axis = PriceAxisItem("right")
        self._plot_price.getPlotItem().setAxisItems({"right": self._price_axis})
        self._plot_price.showAxis("right")
        self._plot_price.setLabel("right", "价格", color=pal["axis"], size=f"{fs(14)}pt")
        self._price_axis.setTextPen(pg.mkPen(pal["axis"]))
        self._price_axis.setStyle(tickFont=axis_font)
        self._price_axis.setWidth(scaled_size(88))
        lay.addWidget(self._plot_price, 3)

        self._plot_vol = pg.PlotWidget(background=pal["bg"])
        self._plot_vol.setMenuEnabled(False)
        self._plot_vol.showGrid(x=True, y=True, alpha=pal["grid_alpha"])
        self._plot_vol.setXLink(self._plot_price)
        self._plot_vol.setLabel("left", "手", color=pal["axis"], size=f"{fs(14)}pt")
        self._plot_vol.getAxis("left").setTextPen(pg.mkPen(pal["axis"]))
        self._plot_vol.getAxis("left").setWidth(scaled_size(88))
        self._plot_vol.getAxis("left").setStyle(tickFont=axis_font)
        self._time_axis = self._plot_vol.getAxis("bottom")
        self._time_axis.setTextPen(pg.mkPen(pal["axis"]))
        self._time_axis.setStyle(tickFont=axis_font)
        lay.addWidget(self._plot_vol, 1)

        self._hint = QLabel("")
        self._hint.setAlignment(Qt.AlignCenter)
        self._hint.setStyleSheet(f"color: {pal['axis']}; font-size: {fs(14)}px; padding: 3px;")
        lay.addWidget(self._hint)

        self._period_combo.currentTextChanged.connect(self._reload)
        disable_scroll_on_selectors(self)

    def _current_period(self):
        return 1 if self._period_combo.currentText() == "1 分" else 15

    def set_period(self, period):
        """外部设置 1/15 分钟周期；仅在文本变化时触发一次重载。"""
        text = "1 分" if int(period) == 1 else "15 分"
        if self._period_combo.currentText() == text:
            return
        self._period_combo.blockSignals(True)
        self._period_combo.setCurrentText(text)
        self._period_combo.blockSignals(False)
        self._reload()

    @staticmethod
    def _session_x(t):
        minutes = t.hour * 60 + t.minute
        if minutes <= _MORNING_END:
            return float(minutes - 9 * 60 - 30)
        if minutes >= _AFTERNOON_START:
            return 121.0 + float(minutes - _AFTERNOON_START)
        return _LUNCH_BOUNDARY

    @staticmethod
    def _time_ticks():
        return [(
            [(0, "09:30"), (30, "10:00"), (60, "10:30"), (90, "11:00"),
             (120, "11:30"), (121, "13:00"), (151, "13:30"),
             (181, "14:00"), (211, "14:30"), (241, "15:00")]
        )]

    def load_stock(self, code, name, date_str, provider, adjust_mode="qfq",
                   baseline_close=None, price_scale=1.0):
        self._code = code
        self._name = name or ""
        self._date_str = date_str
        self._provider = provider
        self._adjust_mode = adjust_mode
        self._baseline_close = baseline_close
        self._price_scale = self._normalize_price_scale(price_scale)
        self._external_frames = {}
        self.setWindowTitle(f"{self._name} {code} {date_str} 分钟走势")
        self._reload()

    def set_external_minute(self, period, df):
        """注入盘中网络拉取的当日分钟线（period=1/15）；None 表示拉取失败。"""
        self._external_frames[int(period)] = df
        if self._current_period() == int(period):
            self._reload()

    def _add_crosshair_items(self):
        """在价格图上创建可复用十字线和左右轴数值标签。"""
        pen = pg.mkPen("#8b949e", width=1, style=Qt.DashLine)
        self._cross_vline = pg.InfiniteLine(angle=90, movable=False, pen=pen)
        self._cross_hline = pg.InfiniteLine(angle=0, movable=False, pen=pen)
        self._cross_left_label = pg.TextItem("", color="#8b949e", anchor=(0, 0.5), ensureInBounds=True)
        self._cross_right_label = pg.TextItem("", color="#8b949e", anchor=(1, 0.5), ensureInBounds=True)
        for item in (self._cross_vline, self._cross_hline,
                     self._cross_left_label, self._cross_right_label):
            self._plot_price.addItem(item)
            item.hide()
        if getattr(self, "_mouse_proxy", None) is None:
            self._mouse_proxy = pg.SignalProxy(
                self._plot_price.scene().sigMouseMoved,
                rateLimit=60,
                slot=self._on_price_mouse_moved,
            )

    def _hide_crosshair(self):
        for attr in ("_cross_vline", "_cross_hline",
                     "_cross_left_label", "_cross_right_label"):
            item = getattr(self, attr, None)
            if item is not None:
                item.hide()

    def _on_price_mouse_moved(self, evt):
        if evt is None:
            self._hide_crosshair()
            return
        if not hasattr(self, "_cross_vline"):
            return
        pos = evt[0]
        vb = self._plot_price.getViewBox()
        if not self._plot_price.sceneBoundingRect().contains(pos):
            self._hide_crosshair()
            return
        mouse = vb.mapSceneToView(pos)
        x, y = float(mouse.x()), float(mouse.y())
        xmin, xmax = vb.viewRange()[0]
        ymin, ymax = vb.viewRange()[1]
        if not (xmin <= x <= xmax and ymin <= y <= ymax):
            self._hide_crosshair()
            return
        base = getattr(self, "_base_close", 0.0) or 1.0
        price = base * (1.0 + y / 100.0)
        self._cross_vline.setPos(x)
        self._cross_hline.setPos(y)
        self._cross_left_label.setText(f"{y:.2f}%")
        self._cross_left_label.setPos(xmin, y)
        self._cross_right_label.setText(f"{price:.2f}")
        self._cross_right_label.setPos(xmax, y)
        for item in (self._cross_vline, self._cross_hline,
                     self._cross_left_label, self._cross_right_label):
            item.show()

    @staticmethod
    def _minute_reference_price(df):
        closes = pd.to_numeric(df["close"], errors="coerce").dropna()
        if len(closes) > 0:
            return float(closes.head(5).median())
        opens = pd.to_numeric(df["open"], errors="coerce").dropna()
        return float(opens.iloc[0]) if len(opens) > 0 else 0.0

    @classmethod
    def _resolve_base_close(cls, baseline_close, df):
        reference = cls._minute_reference_price(df)
        base_close = baseline_close
        if base_close is None or base_close <= 0:
            base_close = reference
        elif reference > 0 and abs(base_close / reference - 1.0) > _MAX_BASELINE_DEVIATION:
            base_close = reference
        if base_close is None or base_close <= 0:
            base_close = 1.0
        return float(base_close)

    @staticmethod
    def _sanitize_minute_df(df):
        required = ["datetime", "open", "high", "low", "close"]
        if not all(col in df.columns for col in required):
            return None
        df = df.copy()
        for col in ("open", "high", "low", "close"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.replace([np.inf, -np.inf], np.nan)
        df = df.dropna(subset=["open", "high", "low", "close"])
        df = df[(df["open"] > 0) & (df["high"] > 0) & (df["low"] > 0) & (df["close"] > 0)]
        df = df[df["high"] >= df["low"]]
        df = df[df["high"] >= df[["open", "close"]].max(axis=1)]
        df = df[df["low"] <= df[["open", "close"]].min(axis=1)]
        df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
        df = df.dropna(subset=["datetime"])
        if df.empty:
            return None
        df["_x"] = df["datetime"].map(MinuteKlinePanel._session_x).astype(float)
        df = df.drop_duplicates(subset=["_x"], keep="last")
        df = df.sort_values("_x").reset_index(drop=True)
        if df.empty:
            return None
        return df

    @staticmethod
    def _normalize_price_scale(price_scale):
        """复权折算比：非法值（None/NaN/<=0/非数）一律按 1.0。"""
        try:
            scale = float(price_scale)
        except (TypeError, ValueError):
            return 1.0
        if not math.isfinite(scale) or scale <= 0.0:
            return 1.0
        return scale

    def _apply_price_scale(self, df):
        """把未复权 OHLC 折算到 baseline_close 所在尺度。

        后复权下单日分钟帧在 Adjuster 里是空操作，不补这一步整张图会整体错位。
        price_scale == 1.0 时原样返回。基准缺省（独立弹窗）时涨跌幅按帧内参考价
        计算，与是否折算无关，所以这里不会改变独立弹窗的显示。
        """
        scale = self._price_scale
        if df is None or df.empty or scale == 1.0:
            return df
        out = df.copy()
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce") * scale
        return out

    def _reload(self):
        self._plot_price.clear()
        self._plot_vol.clear()
        period = self._current_period()
        df = None
        external = self._external_frames.get(period)
        if external is not None and not external.empty:
            df = external.copy()
        elif self._provider is not None:
            try:
                df = self._provider.get_minute_kline(self._code, period,
                                                     self._date_str, "none")
            except Exception as exc:
                self._hint.setText(f"分钟数据读取失败: {exc}")
                self._hint.show()
                self._plot_price.hide()
                self._plot_vol.hide()
                return
        if df is None or len(df) == 0:
            self._hint.setText("该日无分钟数据")
            self._hint.show()
            self._plot_price.hide()
            self._plot_vol.hide()
            return
        df = self._sanitize_minute_df(df)
        if df is None:
            self._hint.setText("该日分钟数据无有效OHLC")
            self._hint.show()
            self._plot_price.hide()
            self._plot_vol.hide()
            return
        df = self._apply_price_scale(df)
        self._hint.hide()
        self._plot_price.show()
        self._plot_vol.show()

        base_close = self._resolve_base_close(self._baseline_close, df)
        self._base_close = base_close

        pct_df = df.copy()
        for col in ("open", "high", "low", "close"):
            pct_df[col] = (pct_df[col].astype(float) / base_close - 1.0) * 100.0

        self._price_axis.set_base_close(base_close)
        candle = CandlestickItem()
        candle.set_data(pct_df, x_col="_x")
        self._plot_price.addItem(candle)
        self._plot_price.addItem(
            pg.InfiniteLine(pos=0, angle=0,
                            pen=pg.mkPen("#8b949e", width=1, style=Qt.DashLine)),
            ignoreBounds=True)

        volume_col = "volume" if "volume" in df.columns else ("vol" if "vol" in df.columns else None)
        if volume_col is not None:
            vols = pd.to_numeric(df[volume_col], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64)
            if float(vols.max()) >= 1_000_000.0:
                heights = vols / 1_000_000.0
                self._plot_vol.setLabel("left", "万手", color="#8b949e", size=f"{fs(14)}pt")
            else:
                heights = vols / 100.0
                self._plot_vol.setLabel("left", "手", color="#8b949e", size=f"{fs(14)}pt")
            colors = np.where(df["close"].to_numpy(dtype=np.float64) >= df["open"].to_numpy(dtype=np.float64),
                              "#f85149", "#3fb950")
            bar = pg.BarGraphItem(x=df["_x"].to_numpy(dtype=np.float64), height=heights,
                                  width=0.6, brushes=[pg.mkBrush(c) for c in colors])
            self._plot_vol.addItem(bar)

        lunch_pen = pg.mkPen("#8b949e", width=1, style=Qt.DashLine)
        self._plot_price.addItem(pg.InfiniteLine(pos=_LUNCH_BOUNDARY, angle=90, pen=lunch_pen), ignoreBounds=True)
        self._plot_vol.addItem(pg.InfiniteLine(pos=_LUNCH_BOUNDARY, angle=90, pen=lunch_pen), ignoreBounds=True)

        self._time_axis.setTicks(self._time_ticks())
        xs = pct_df["_x"].to_numpy(dtype=np.float64)
        low = float(pct_df["low"].min())
        high = float(pct_df["high"].max())
        pad = max((high - low) * 0.08, 0.5)
        tick_values = set([low, high])
        if low <= 0.0 <= high:
            tick_values.add(0.0)
        if high - low > 1.0:
            for q in (0.25, 0.5, 0.75):
                tick_values.add(round(low + (high - low) * q, 2))
        ordered = sorted(tick_values)
        self._plot_price.getAxis("left").setTicks(
            [[(v, f"{v:.2f}%") for v in ordered], []])
        self._price_axis.setTicks(
            [[(v, f"{base_close * (1.0 + v / 100.0):.2f}") for v in ordered], []])
        self._plot_price.setXRange(float(xs.min()) - 0.5, float(xs.max()) + 0.5, padding=0)
        self._plot_price.setYRange(low - pad, high + pad, padding=0)
        self._plot_vol.autoRange()
        self._add_crosshair_items()


MinuteKlineDialog = MinuteKlinePanel
