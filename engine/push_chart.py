# -*- coding: utf-8 -*-
"""推送用 K 线图（Windows GDI 离屏绘制 + 自写 PNG 编码，无 Qt 依赖）。

- 可在任意后台线程绘制（推送线程直接用），不需要 GUI 主线程。
- 非 Windows（无 GDI）时 available() 为 False，调用方退回纯文字推送。

图面：近 N 根日 K（红涨绿跌）+ MA5/10/20 + 成交量 + 价格/日期刻度 + 最新价虚线。
"""
import ctypes
import ctypes.wintypes as wt
import logging
import struct
import sys
import zlib

log = logging.getLogger("youling.push.image")

DEFAULT_WIDTH = 1000
DEFAULT_HEIGHT = 620
DEFAULT_DISPLAY_BARS = 20

_UP = "#d32f2f"
_DOWN = "#16a34a"
_MA_COLORS = {5: "#f59f00", 10: "#1c7ed6", 20: "#9c36b5"}
_GRID = "#e9edf2"
_AXIS = "#5b6470"
_TITLE = "#1f2328"
_LAST_LINE = "#8a94a6"
_FONT_FAMILY = "Microsoft YaHei"

_PS_SOLID, _PS_DASH = 0, 2
_DT_LEFT, _DT_CENTER, _DT_RIGHT = 0x0, 0x1, 0x2
_DT_VCENTER, _DT_SINGLELINE = 0x4, 0x20

_font_cache = {}
_gdi_ready = False


def available() -> bool:
    """当前环境能否用 GDI 出图（非 Windows 返回 False）。"""
    return sys.platform == "win32"


def _color(hex_str: str) -> int:
    """#RRGGBB → Windows COLORREF(0x00BBGGRR)。"""
    s = str(hex_str or "").lstrip("#")
    if len(s) != 6:
        return 0x00000000
    r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    return (b << 16) | (g << 8) | r


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD),
                ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def _gdi():
    """初始化并返回 (gdi32, user32)，只做一次。"""
    global _gdi_ready
    gdi, user = ctypes.windll.gdi32, ctypes.windll.user32
    if not _gdi_ready:
        gdi.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi.CreateDIBSection.restype = ctypes.c_void_p
        gdi.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_uint, ctypes.c_void_p,
                                         ctypes.c_void_p, ctypes.c_uint]
        gdi.CreatePen.restype = ctypes.c_void_p
        gdi.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        gdi.CreateSolidBrush.restype = ctypes.c_void_p
        gdi.CreateSolidBrush.argtypes = [ctypes.c_uint]
        gdi.CreateFontW.restype = ctypes.c_void_p
        gdi.SetTextColor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        gdi.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        gdi.SelectObject.restype = ctypes.c_void_p
        gdi.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi.MoveToEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_void_p]
        gdi.LineTo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        gdi.Polyline.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        user.FillRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        user.DrawTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int,
                                   ctypes.c_void_p, ctypes.c_uint]
        _gdi_ready = True
    return gdi, user


def _font(size: int, bold: bool = False):
    key = (int(size), bool(bold))
    handle = _font_cache.get(key)
    if handle:
        return handle
    gdi, _ = _gdi()
    handle = gdi.CreateFontW(-int(size), 0, 0, 0, 700 if bold else 400,
                             0, 0, 0, 134, 0, 0, 5, 0, _FONT_FAMILY)
    _font_cache[key] = handle
    return handle


class _Canvas:
    """GDI 内存画布：绘制图元 + 导出 PNG。"""

    def __init__(self, width: int, height: int, background: str = "#ffffff"):
        self.w, self.h = int(width), int(height)
        self.gdi, self.user = _gdi()
        self.hdc = self.gdi.CreateCompatibleDC(0)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.w
        bmi.bmiHeader.biHeight = -self.h  # 负值 = 自上而下
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        self.bits = ctypes.c_void_p()
        self.hbm = self.gdi.CreateDIBSection(
            self.hdc, ctypes.byref(bmi), 0, ctypes.byref(self.bits), 0, 0)
        self._old_bmp = self.gdi.SelectObject(self.hdc, self.hbm)
        self.rect(0, 0, self.w, self.h, background)

    def close(self):
        try:
            self.gdi.SelectObject(self.hdc, self._old_bmp)
            self.gdi.DeleteObject(self.hbm)
            self.gdi.DeleteDC(self.hdc)
        except Exception:
            pass

    # ── 图元 ──
    def rect(self, x, y, w, h, color):
        brush = self.gdi.CreateSolidBrush(_color(color))
        r = wt.RECT(int(x), int(y), int(x + w), int(y + h))
        self.user.FillRect(self.hdc, ctypes.byref(r), brush)
        self.gdi.DeleteObject(brush)

    def line(self, x1, y1, x2, y2, color, width=1, dashed=False):
        pen = self.gdi.CreatePen(_PS_DASH if dashed else _PS_SOLID, int(width),
                                 _color(color))
        old = self.gdi.SelectObject(self.hdc, pen)
        self.gdi.MoveToEx(self.hdc, int(x1), int(y1), None)
        self.gdi.LineTo(self.hdc, int(x2), int(y2))
        self.gdi.SelectObject(self.hdc, old)
        self.gdi.DeleteObject(pen)

    def polyline(self, points, color, width=2):
        if len(points) < 2:
            return
        arr = (wt.POINT * len(points))(*( (int(x), int(y)) for x, y in points ))
        pen = self.gdi.CreatePen(_PS_SOLID, int(width), _color(color))
        old = self.gdi.SelectObject(self.hdc, pen)
        self.gdi.Polyline(self.hdc, arr, len(points))
        self.gdi.SelectObject(self.hdc, old)
        self.gdi.DeleteObject(pen)

    def text(self, x, y, w, h, value, size=13, bold=False, color="#333333",
             align="left"):
        flag = _DT_SINGLELINE | _DT_VCENTER
        if align == "right":
            flag |= _DT_RIGHT
        elif align == "center":
            flag |= _DT_CENTER
        self.gdi.SelectObject(self.hdc, _font(size, bold))
        self.gdi.SetTextColor(self.hdc, _color(color))
        self.gdi.SetBkMode(self.hdc, 1)  # TRANSPARENT
        r = wt.RECT(int(x), int(y), int(x + w), int(y + h))
        self.user.DrawTextW(self.hdc, str(value), -1, ctypes.byref(r), flag)

    def to_png(self) -> bytes:
        raw = ctypes.string_at(self.bits, self.w * self.h * 4)
        rows = []
        for y in range(self.h):
            off = y * self.w * 4
            row = raw[off:off + self.w * 4]
            out = bytearray(self.w * 3)
            out[0::3] = row[2::4]
            out[1::3] = row[1::4]
            out[2::3] = row[0::4]
            rows.append(bytes(out))
        return _png_bytes(self.w, self.h, rows)


def _png_bytes(width: int, height: int, rows) -> bytes:
    """把 RGB 行数据编码成 PNG（filter 0）。"""
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff))

    header = struct.pack(">IIBBBBB", int(width), int(height), 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _moving_average(bars, period):
    """收盘价均线，长度与 bars 对齐（不足周期处为 None）。"""
    out, total = [], 0.0
    for i, bar in enumerate(bars):
        total += float(bar.get("close", 0) or 0)
        if i >= period:
            total -= float(bars[i - period].get("close", 0) or 0)
        out.append(total / period if i >= period - 1 else None)
    return out


def _fmt_date(d):
    s = str(d or "")
    return "%s-%s" % (s[4:6], s[6:8]) if len(s) >= 8 else s


def draw_push_kline_png(spec: dict) -> bytes:
    """把 spec 画成 PNG（bytes）。

    spec: {code, name, bars:[{date,open,high,low,close,vol}, ...], display_bars, width, height}
    """
    if not available():
        raise RuntimeError("推送K线出图仅支持 Windows")
    bars = [b for b in (spec.get("bars") or []) if b]
    if not bars:
        raise ValueError("no bars")
    width = int(spec.get("width") or DEFAULT_WIDTH)
    height = int(spec.get("height") or DEFAULT_HEIGHT)
    n = max(1, int(spec.get("display_bars") or DEFAULT_DISPLAY_BARS))
    shown = bars[-n:]
    start = len(bars) - len(shown)
    canvas = _Canvas(width, height)
    try:
        _draw(canvas, shown, bars, start, str(spec.get("code", "") or ""),
              str(spec.get("name", "") or ""), width, height)
        return canvas.to_png()
    finally:
        canvas.close()


def _draw(c, shown, bars, start, code, name, width, height):
    left, right, top, bottom = 70, 18, 54, 40
    plot_w = max(50, width - left - right)
    vols = [float(b.get("vol", 0) or 0) for b in shown]
    has_vol = max(vols) > 0 if vols else False
    plot_h = (height - top - bottom) * (0.72 if has_vol else 1.0)
    vol_top = top + plot_h + 10
    vol_h = height - bottom - vol_top if has_vol else 0

    # ── 标题 / 最新价 ──
    c.text(left - 10, 6, plot_w, 26, "%s %s  近%d日K线" % (code, name, len(shown)),
           size=22, bold=True, color=_TITLE)
    last_close = float(shown[-1].get("close", 0) or 0)
    prev_close = float(bars[start - 1].get("close", 0) or 0) if start > 0 else 0.0
    info = "最新 %.2f" % last_close
    if prev_close > 0:
        info += "  %+.2f%%" % ((last_close - prev_close) / prev_close * 100.0)
    c.text(left - 10, 6, plot_w, 26, info, size=16, bold=True,
           color=_UP if last_close >= prev_close else _DOWN, align="right")
    c.text(left - 10, 30, plot_w, 20,
           "%s ~ %s" % (_fmt_date(shown[0]["date"]), _fmt_date(shown[-1]["date"])),
           size=13, color=_AXIS, align="right")

    # ── 价格区间（含窗口内均线）──
    ma_series = {per: _moving_average(bars, per) for per in _MA_COLORS}
    points = [float(b.get("high", 0) or 0) for b in shown]
    points += [float(b.get("low", 0) or 0) for b in shown]
    for series in ma_series.values():
        points += [v for v in series[start:] if v]
    hi, lo = max(points), min(points)
    pad = (hi - lo) * 0.06 or max(abs(hi) * 0.01, 0.01)
    hi, lo = hi + pad, lo - pad

    def y_of(price):
        return top + plot_h - (float(price) - lo) / (hi - lo) * plot_h

    # ── 网格 + 价格刻度 ──
    for i in range(5):
        yy = top + plot_h * i / 4.0
        c.line(left, yy, left + plot_w, yy, _GRID, 1)
        c.text(0, yy - 9, left - 10, 18, "%.2f" % (hi - (hi - lo) * i / 4.0),
               size=13, color=_AXIS, align="right")

    # ── K 线 ──
    slot = plot_w / float(len(shown))
    body = max(2.0, slot * 0.62)
    for i, bar in enumerate(shown):
        cx = left + slot * (i + 0.5)
        o = float(bar.get("open", 0) or 0)
        cl = float(bar.get("close", 0) or 0)
        high = float(bar.get("high", 0) or 0)
        low = float(bar.get("low", 0) or 0)
        color = _UP if cl >= o else _DOWN
        c.line(cx, y_of(high), cx, y_of(low), color, 1)
        top_y, bot_y = y_of(max(o, cl)), y_of(min(o, cl))
        if bot_y - top_y < 1.0:
            bot_y = top_y + 1.0
        c.rect(cx - body / 2.0, top_y, body, bot_y - top_y, color)

    # ── 均线 ──
    legend_x = left + 4
    for per in sorted(_MA_COLORS):
        series = ma_series[per]
        pts = [(left + slot * (i + 0.5), y_of(series[start + i]))
               for i in range(len(shown)) if series[start + i]]
        c.polyline(pts, _MA_COLORS[per], 2)
        c.text(legend_x, top - 22, 56, 18, "MA%d" % per, size=13, bold=True,
               color=_MA_COLORS[per])
        legend_x += 56

    # ── 最新价虚线 ──
    c.line(left, y_of(last_close), left + plot_w, y_of(last_close), _LAST_LINE,
           1, dashed=True)

    # ── 成交量 ──
    if has_vol:
        vmax = max(vols) or 1.0
        c.line(left, vol_top + vol_h, left + plot_w, vol_top + vol_h, _GRID, 1)
        c.text(0, vol_top - 9, left - 10, 18, "量", size=13, color=_AXIS,
               align="right")
        for i, bar in enumerate(shown):
            v = float(bar.get("vol", 0) or 0)
            if v <= 0:
                continue
            bh = max(1.0, vol_h * v / vmax)
            color = _UP if float(bar.get("close", 0) or 0) >= float(bar.get("open", 0) or 0) else _DOWN
            c.rect(left + slot * (i + 0.5) - body / 2.0, vol_top + vol_h - bh,
                   body, bh, color)

    # ── 日期刻度（首/中/尾）──
    for idx in (0, len(shown) // 2, len(shown) - 1):
        c.text(left + slot * idx, height - bottom + 6, max(80.0, slot), 20,
               _fmt_date(shown[idx]["date"]), size=13, color=_AXIS, align="center")
