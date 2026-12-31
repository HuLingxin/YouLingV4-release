# -*- coding: utf-8 -*-
"""分时走势图：价格线、均价线、成交量与实时快照合并。"""
import math

from datetime import datetime

import numpy as np
import pandas as pd
import pyqtgraph as pg
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from ui.minute_kline_dialog import (
    MinuteKlinePanel,
    PriceAxisItem,
    _LUNCH_BOUNDARY,
)
from ui.utils import disable_scroll_on_selectors, fs, scaled_size


class TimeShareChart(QWidget):
    """内嵌式分时走势图，仅用于 `ui.intraday_panel.IntradayPanel`。"""

    sig_snapshot = pyqtSignal(float, float)  # price, pct

    def __init__(self, code, name, date_str, minute_provider, adjust_mode="qfq",
                 baseline_close=None, price_scale=1.0, parent=None, is_dark=True):
        super().__init__(parent)
        self._code = code
        self._name = name or ""
        self._date_str = date_str
        self._provider = minute_provider
        self._adjust_mode = adjust_mode
        self._baseline_close = baseline_close
        self._price_scale = self._normalize_price_scale(price_scale)
        self._is_dark = is_dark
        self._live_quote = None
        self._external_df = None
        self._base_close = 0.0
        self._build_ui()

    def _palette(self):
        if self._is_dark:
            return {
                "bg": "#0d1117", "axis": "#8b949e", "grid_alpha": 0.12,
                "price_line": "#58a6ff", "avg_line": "#e3b341",
                "up": "#f85149", "down": "#3fb950", "zero": "#8b949e",
            }
        return {
            "bg": "#ffffff", "axis": "#57606a", "grid_alpha": 0.14,
            "price_line": "#0969da", "avg_line": "#9a6700",
            "up": "#cf222e", "down": "#1a7f37", "zero": "#57606a",
        }

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        pal = self._palette()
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
        self._plot_vol.setLabel("left", "手", color=pal["axis"], size=f"{fs(14)}pt")
        self._plot_vol.getAxis("left").setTextPen(pg.mkPen(pal["axis"]))
        self._plot_vol.getAxis("left").setWidth(scaled_size(88))
        self._plot_vol.getAxis("left").setStyle(tickFont=axis_font)
        self._time_axis = self._plot_vol.getAxis("bottom")
        self._time_axis.setTextPen(pg.mkPen(pal["axis"]))
        self._time_axis.setStyle(tickFont=axis_font)
        # 与价格图右侧价格轴等宽的隐藏占位轴：让两图绘图区宽度一致，
        # 底部时间刻度/竖网格与上方价格曲线在同一水平位置对齐。
        _vol_right = pg.AxisItem("right")
        _vol_right.setStyle(showValues=False)
        _vol_right.setWidth(scaled_size(88))
        self._plot_vol.getPlotItem().setAxisItems({"right": _vol_right})
        self._plot_vol.showAxis("right")
        lay.addWidget(self._plot_vol, 1)

        self._hint = QLabel("")
        self._hint.setAlignment(Qt.AlignCenter)
        self._hint.setStyleSheet(f"color: {pal['axis']}; font-size: {fs(14)}px; padding: 3px;")
        self._hint.hide()
        lay.addWidget(self._hint)

        disable_scroll_on_selectors(self)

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
        try:
            _xc = ("#e3b341" if self._is_dark else "#8a4b00")
            _xpen = pg.mkPen(_xc, width=1, style=Qt.DashLine)
            self._cross_vline.setPen(_xpen)
            self._cross_hline.setPen(_xpen)
            self._cross_left_label.setColor(_xc)
            self._cross_right_label.setColor(_xc)
        except Exception:
            pass
        if getattr(self, "_has_data", False):
            self._reload()

    def load_stock(self, code, name, date_str, minute_provider, adjust_mode="qfq",
                   baseline_close=None, price_scale=1.0):
        self._code = code
        self._name = name or ""
        self._date_str = date_str
        self._provider = minute_provider
        self._adjust_mode = adjust_mode
        self._baseline_close = baseline_close
        self._price_scale = self._normalize_price_scale(price_scale)
        self._live_quote = None
        self._external_df = None
        self._reload()

    def set_external_minute(self, df):
        """盘中网络拉取到当日分钟线后注入并重绘；None 表示拉取失败。"""
        self._external_df = df
        if self._code:
            self._reload()

    def apply_realtime(self, quote):
        self._live_quote = quote
        if self._code:
            self._reload()

    @staticmethod
    def _normalize_price_scale(price_scale):
        """复权折算比：非法值（None/NaN/<=0/非数）一律按 1.0，等价于不复权。"""
        try:
            scale = float(price_scale)
        except (TypeError, ValueError):
            return 1.0
        if not math.isfinite(scale) or scale <= 0.0:
            return 1.0
        return scale

    def _reload(self):
        self._plot_price.clear()
        self._plot_vol.clear()
        self._hint.hide()
        self._plot_price.show()
        self._plot_vol.show()
        self._has_data = False

        if not self._code:
            self._show_hint("未选择股票")
            return

        df = self._load_local_minute_df()
        df = self._merge_live_quote(df)
        df = self._apply_price_scale(df)
        if df is None or df.empty:
            self._show_hint("该日无分钟数据")
            return

        df = df.sort_values("datetime").reset_index(drop=True)
        base_close = self._resolve_base_close(df)
        if base_close <= 0:
            self._show_hint("缺少昨收基准价，无法绘制分时")
            return
        self._base_close = base_close

        df["pct"] = (df["close"].astype(float) / base_close - 1.0) * 100.0
        self._has_data = True
        self._price_axis.set_base_close(base_close)

        xs = df["_x"].to_numpy(dtype=np.float64)
        self._plot_price.addItem(
            pg.InfiniteLine(pos=0.0, angle=0,
                            pen=pg.mkPen(self._palette()["zero"], width=1, style=Qt.DashLine)),
            ignoreBounds=True)
        self._plot_price.plot(xs, df["pct"].to_numpy(dtype=np.float64),
                              pen=pg.mkPen(self._palette()["price_line"], width=2))

        avg_pct = self._average_price_pct(df, base_close, self._price_scale)
        if avg_pct is not None:
            mask = pd.notna(avg_pct)
            self._plot_price.plot(
                xs[mask.to_numpy(dtype=bool)],
                avg_pct[mask].to_numpy(dtype=np.float64),
                pen=pg.mkPen(self._palette()["avg_line"], width=2))

        self._draw_volume(df, base_close)
        self._add_session_lines()
        self._time_axis.setTicks(MinuteKlinePanel._time_ticks())

        low = float(df["pct"].min())
        high = float(df["pct"].max())
        if avg_pct is not None and pd.notna(avg_pct).any():
            low = min(low, float(avg_pct.min()))
            high = max(high, float(avg_pct.max()))
        # 当日盘中最高/最低成交价（分钟 high/low 极值 ∪ 实时快照），换算成
        # 相对昨收的百分比；纵轴以 0% 为中线上下等幅对称（同花顺口径：
        # 只随当日实际高低价放大，不按涨跌停固定，但 -% 与 +% 保持同刻度）
        day_high, day_low = self._day_high_low(df)
        if day_high and day_low:
            high_pct = (day_high / base_close - 1.0) * 100.0
            low_pct = (day_low / base_close - 1.0) * 100.0
            low = min(low, low_pct)
            high = max(high, high_pct)
            # 当日最高/最低价水平虚线（贯穿整图左右，便于看到高低点位置）
            dash_pen = pg.mkPen(self._palette()["axis"], width=1, style=Qt.DashLine)
            self._plot_price.addItem(
                pg.InfiniteLine(pos=high_pct, angle=0, pen=dash_pen), ignoreBounds=True)
            self._plot_price.addItem(
                pg.InfiniteLine(pos=low_pct, angle=0, pen=dash_pen), ignoreBounds=True)
        half = max(abs(low), abs(high))
        # 刻度统一为 1/2/5x10^k 整档等距（0% 必在正中间），正负对称；
        # 实际最高/最低价包含在半幅内由曲线端点体现，不再塞入非整小数刻度。
        ticks, top = self._nice_axis_ticks(half)
        # 涨跌停票：整档取整会把 10% 票顶到 15%、20% 票顶到 25%，多出一截空白。
        # 只有当日最高/最低价真的打到涨跌停价时，才把最顶刻度收回到该股涨跌幅限制；
        # 普通票/未触板完全沿用原逻辑。用现有 domain.limit_price 判板/算价。
        hit_limit = False
        try:
            from domain.limit_price import get_limit_pct, limit_price as _limit_price
            lim = float(get_limit_pct(self._code, self._name or "")) * 100.0
            if lim > 0 and base_close > 0 and top > lim:
                up_lim = _limit_price(base_close, lim / 100.0)
                dn_lim = _limit_price(base_close, -lim / 100.0)
                _hi = float(day_high or 0.0)
                _lo = float(day_low or 0.0)
                hit_limit = ((up_lim and _hi >= up_lim - 1e-6) or
                             (dn_lim and _lo and _lo <= dn_lim + 1e-6))
                if not hit_limit:
                    # 极端时 high/low 百分比也能判到（价格口径的小数误差）
                    hit_limit = (high >= lim - 0.05 or low <= -lim + 0.05)
            # 只有最高/最低价贴近涨跌停（不超过上限 1 个百分点）才算触板；
            # 换算尺度异常/数据异常导致远超限制时不把刻度错误压到 limit。
            if hit_limit:
                hit_limit = ((high >= lim - 0.05 and high <= lim + 1.0) or
                             (low <= -lim + 0.05 and low >= -lim - 1.0))
            if hit_limit:
                _step = (ticks[1] - ticks[0]) if len(ticks) > 1 else 0.0
                if _step <= 0 or abs(lim / _step - round(lim / _step)) > 1e-6:
                    _step = lim / 5.0
                    _n = 5
                else:
                    _n = int(round(lim / _step))
                top = lim
                ticks = [i * _step for i in range(-_n, _n + 1)]
        except Exception:
            hit_limit = False
        if hit_limit:
            # 涨停/跌停上方仍要留空白：按真实绘图像素，留至少“字高 + 一点余量”，
            # 保证鼠标在涨停价时十字线的百分比/价格标签完整显示、不被顶部裁掉。
            try:
                _ph = float(self._plot_price.getViewBox().height())
                if _ph < 50.0:
                    raise ValueError("plot not laid out yet")
                _need_px = max(18.0, float(fs(13)) + 8.0)
                # 试 25% 上沿留白：10% 涨停 → 顶部约 12.5%（无 15 刻度），给标签足够空间
                pad = max(top * 0.25, 0.5, (2.0 * top) * _need_px / _ph)
            except Exception:
                pad = max(top * 0.25, 0.5)
        else:
            pad = max(top * 0.1, 0.3) if top > 0.0 else 0.3
        y_half = max(top, half) + pad
        self._plot_price.getAxis("left").setTicks(
            [[(v, self._format_pct_tick(v)) for v in ticks], []])
        self._price_axis.setTicks(
            [[(v, f"{base_close * (1.0 + v / 100.0):.2f}") for v in ticks], []])
        # 0% 居中：上下限对称等幅，上沿吸到整档，超出实际高低价的边距不超过一档
        self._plot_price.setYRange(-y_half, y_half, padding=0)
        # 成交量范围显式给出（X 与价格图固定一致，Y=0~量能峰值*1.15），
        # 不依赖 autoRange/XLink 在局部重绘时把 X 拉回“仅到最新点”。
        self._plot_vol.getViewBox().setRange(
            xRange=(-0.5, 241.5),
            yRange=(0.0, getattr(self, "_vol_peak", 0.0) * 1.15 + 1e-9),
            padding=0)
        # X 轴固定为完整交易时段：09:30~15:00（241 个坐标点，午休无留白）。
        # 盘中只向右延长曲线，右缘永远停在 15:00，不随时间推移贴边。
        self._plot_price.setXRange(-0.5, 241.5, padding=0)
        self._add_crosshair_items()

        last = df.iloc[-1]
        self.sig_snapshot.emit(float(last["close"]), float(last["pct"]))

    def _day_high_low(self, df):
        """当日盘中最高/最低成交价：分钟 high/low 极值 ∪ 实时快照取大/取小。"""
        ex_high = ex_low = None
        try:
            hi = pd.to_numeric(df.get("high"), errors="coerce")
            lo = pd.to_numeric(df.get("low"), errors="coerce")
            if hi is not None and hi.notna().any():
                ex_high = float(hi.max())
            if lo is not None and lo.notna().any():
                ex_low = float(lo.min())
        except Exception:
            pass
        q = self._live_quote or {}
        try:
            qh = float(q.get("high") or 0)
            ql = float(q.get("low") or 0)
            if qh > 0:
                ex_high = qh if ex_high is None else max(ex_high, qh)
            if ql > 0:
                ex_low = ql if ex_low is None else min(ex_low, ql)
        except Exception:
            pass
        if ex_high is None or ex_low is None or ex_low > ex_high:
            return None, None
        return ex_high, ex_low

    def _load_local_minute_df(self):
        if self._external_df is not None and not self._external_df.empty:
            return MinuteKlinePanel._sanitize_minute_df(self._external_df.copy())
        if self._provider is None:
            return None
        try:
            df = self._provider.get_minute_kline(self._code, 1, self._date_str, "none")
        except Exception:
            return None
        if df is None or df.empty:
            return None
        return MinuteKlinePanel._sanitize_minute_df(df)

    def _apply_price_scale(self, df):
        """把未复权 OHLC 折算到 base_close 所在尺度。

        日线复权基准 + 未复权分钟帧会让整张图错位（后复权单日帧在 Adjuster 里是
        空操作），这里统一补折算；price_scale == 1.0 时原样返回。
        """
        scale = self._price_scale
        if df is None or df.empty or scale == 1.0:
            return df
        out = df.copy()
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out[col] = pd.to_numeric(out[col], errors="coerce") * scale
        return out

    def _merge_live_quote(self, df):
        q = self._live_quote
        if not q:
            return df
        price = float(q.get("price") or 0)
        if price <= 0:
            return df
        open_p = float(q.get("open") or price)
        high = float(q.get("high") or price)
        low = float(q.get("low") or price)
        now = datetime.now()
        cur = now.replace(second=0, microsecond=0)

        if df is None or df.empty:
            rows = []
            if cur.time().hour * 60 + cur.time().minute >= 9 * 60 + 30:
                rows.append({"datetime": cur.replace(hour=9, minute=30),
                             "open": open_p, "high": open_p, "low": open_p,
                             "close": open_p, "amount": 0.0, "volume": 0})
            rows.append({"datetime": cur,
                         "open": open_p, "high": high, "low": low,
                         "close": price, "amount": 0.0, "volume": 0})
            out = pd.DataFrame(rows)
        else:
            out = df.copy()
            cur_x = MinuteKlinePanel._session_x(cur)
            idx = out.index[out["_x"] == cur_x].tolist()
            if idx:
                i = idx[0]
                out.at[i, "close"] = price
                out.at[i, "high"] = max(float(out.at[i, "high"]), high)
                out.at[i, "low"] = min(float(out.at[i, "low"]), low)
            else:
                row = {"datetime": cur, "open": price, "high": price,
                       "low": price, "close": price, "amount": 0.0, "volume": 0}
                out = pd.concat([out, pd.DataFrame([row])], ignore_index=True)
                out["datetime"] = pd.to_datetime(out["datetime"], errors="coerce")
                out = out.dropna(subset=["datetime"])
                out["_x"] = out["datetime"].map(MinuteKlinePanel._session_x).astype(float)
        out["datetime"] = pd.to_datetime(out["datetime"], errors="coerce")
        out = out.dropna(subset=["datetime"])
        out["_x"] = out["datetime"].map(MinuteKlinePanel._session_x).astype(float)
        return out

    def _resolve_base_close(self, df):
        base = self._baseline_close
        if base is None or base <= 0:
            base = MinuteKlinePanel._minute_reference_price(df)
        if base is None or base <= 0:
            base = float(df["close"].iloc[0])
        return float(base)

    @staticmethod
    def _choose_average_unit(cum_amount, cum_volume, price_ref):
        """TDX 分钟成交量可能为股或手，这里按最接近成交价的口径选单位。

        price_ref 必须是**与 cum_amount / cum_volume 同口径**的价格（未复权）。
        """
        with np.errstate(divide="ignore", invalid="ignore"):
            a = cum_amount / cum_volume
            b = cum_amount / (cum_volume * 100.0)
        if price_ref is None or len(price_ref) == 0:
            return np.where(np.isfinite(a), a, b)
        valid_a = np.isfinite(a) & (a > 0)
        valid_b = np.isfinite(b) & (b > 0)
        if not valid_a.any() and not valid_b.any():
            return a
        med = float(np.nanmedian(price_ref.to_numpy(dtype=np.float64)))
        if med <= 0:
            return np.where(valid_a, a, b)
        err_a = np.where(valid_a, np.abs(a / med - 1.0), np.inf)
        err_b = np.where(valid_b, np.abs(b / med - 1.0), np.inf)
        return np.where(err_a <= err_b, a, b)

    @classmethod
    def _average_price_pct(cls, df, base_close, price_scale=1.0):
        """当日均价线（同花顺口径：累计成交额 / 累计成交量）。

        amount / volume 算出的是**未复权**成交均价，而 base_close 是复权后的昨收；
        不折算整条线就平移 (1/price_scale - 1)，纵轴会跟着虚高。price_scale 取
        「日线复权收盘(D) / 日线未复权收盘(D)」，把均价线折算到基准所在尺度。
        单位判定也用折算后的未复权参考价，避免 scale 偏小时被误判成「元/手」。
        """
        scale = cls._normalize_price_scale(price_scale)
        if "amount" in df.columns:
            amount = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
        else:
            amount = pd.Series(0.0, index=df.index)
        if "volume" in df.columns:
            volume = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
        else:
            volume = pd.Series(0.0, index=df.index)
        valid = (amount > 0) & (volume > 0)
        if not valid.any():
            return None
        cum_amount = amount[valid].cumsum()
        cum_volume = volume[valid].cumsum()
        avg_price = cls._choose_average_unit(cum_amount, cum_volume,
                                            df.loc[valid, "close"] / scale)
        out = pd.Series(np.nan, index=df.index, dtype=float)
        out.loc[valid] = (avg_price * scale / base_close - 1.0) * 100.0
        return out

    def _draw_volume(self, df, base_close):
        self._vol_peak = 0.0
        if "volume" not in df.columns:
            return
        volume = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
        xs = df["_x"].to_numpy(dtype=np.float64)
        if float(volume.max()) <= 0:
            return
        if float(volume.max()) >= 1_000_000.0:
            heights = volume.to_numpy(dtype=np.float64) / 1_000_000.0
            label = "万手"
        else:
            heights = volume.to_numpy(dtype=np.float64) / 100.0
            label = "手"
        self._vol_peak = float(heights.max()) if len(heights) else 0.0
        self._plot_vol.setLabel("left", label, color=self._palette()["axis"],
                                size=f"{fs(14)}pt")
        colors = np.where(df["close"].to_numpy(dtype=np.float64) >= base_close,
                          self._palette()["up"], self._palette()["down"])
        self._plot_vol.addItem(pg.BarGraphItem(
            x=xs, height=heights, width=0.6,
            brushes=[pg.mkBrush(c) for c in colors]))

    def _add_session_lines(self):
        pen = pg.mkPen(self._palette()["zero"], width=1, style=Qt.DashLine)
        self._plot_price.addItem(pg.InfiniteLine(pos=_LUNCH_BOUNDARY, angle=90, pen=pen),
                                 ignoreBounds=True)
        self._plot_vol.addItem(pg.InfiniteLine(pos=_LUNCH_BOUNDARY, angle=90, pen=pen),
                               ignoreBounds=True)

    @staticmethod
    def _nice_step(half):
        """按半幅约 5 档(全幅约 10 档)的目标选 1/2/5x10^k 整步长。"""
        half = float(half)
        if half <= 0.0:
            return 0.0
        target = half / 5.0
        mag = 10.0 ** math.floor(math.log10(max(target, 1e-9)))
        for cand in (mag, 2.0 * mag, 5.0 * mag):
            if cand >= target:
                return cand
        return 10.0 * mag

    @staticmethod
    def _nice_axis_ticks(half):
        """返回 (等距刻度值列表, 上沿刻度值)：0 必在列表正中，间距为整档。"""
        half = float(half)
        if half <= 0.0:
            return [0.0], 0.0
        step = TimeShareChart._nice_step(half)
        top = step * int(math.ceil(half / step))
        n = int(round(top / step))
        return [float(i * step) for i in range(-n, n + 1)], float(top)

    @staticmethod
    def _format_pct_tick(v):
        """刻度标签：正数带 +，不补多余尾零，0 显示 0%。"""
        if abs(v) < 1e-9:
            return "0%"
        s = f"{v:.2f}".rstrip("0").rstrip(".")
        return f"+{s}%" if v > 0 else f"{s}%"

    def _show_hint(self, text):
        self._hint.setText(text)
        self._hint.show()
        self._plot_price.hide()
        self._plot_vol.hide()

    def _add_crosshair_items(self):
        # 鼠标十字线及其左右动态标签用金色/橙色（沿用均价线同系色）；不动 Y 轴刻度文字颜色
        _xc = ("#e3b341" if self._is_dark else "#8a4b00")
        pen = pg.mkPen(_xc, width=1, style=Qt.DashLine)
        self._cross_vline = pg.InfiniteLine(angle=90, movable=False, pen=pen)
        self._cross_hline = pg.InfiniteLine(angle=0, movable=False, pen=pen)
        # 锚点在文字底部 → 文字放在横线上方，不再压在线上
        self._cross_left_label = pg.TextItem("", color=_xc,
                                             anchor=(0, 1), ensureInBounds=True)
        self._cross_right_label = pg.TextItem("", color=_xc,
                                              anchor=(1, 1), ensureInBounds=True)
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
        if evt is None or not hasattr(self, "_cross_vline"):
            self._hide_crosshair()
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
        # 放在横线上方：留 ~4px 的间隙（按当前视口高度换算成数据坐标）
        try:
            _gap = max(0.0, (ymax - ymin) * 4.0 /
                       max(1.0, float(self._plot_price.getViewBox().height())))
        except Exception:
            _gap = 0.0
        self._cross_left_label.setPos(xmin, y + _gap)
        self._cross_right_label.setText(f"{price:.2f}")
        self._cross_right_label.setPos(xmax, y + _gap)
        for item in (self._cross_vline, self._cross_hline,
                     self._cross_left_label, self._cross_right_label):
            item.show()
