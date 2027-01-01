# -*- coding: utf-8 -*-
from PyQt5.QtCore import QSettings, QObject, QEvent
from PyQt5.QtWidgets import QComboBox, QAbstractSpinBox, QWidget

from engine.app_settings import INI_FORMAT, INI_PATH
from ui.settings_schema import get_setting

class _WheelGuard(QObject):
    """拦截滚轮事件：鼠标悬停滚动时不改选择控件（日期/时间/数值/下拉）的值。"""

    def __init__(self, widget, parent=None):
        super().__init__(parent)
        self._widget = widget

    def _inside_open_popup(self, obj):
        """事件目标是否位于已展开的下拉列表中：是则放行，允许列表滚动。"""
        combo = self._widget
        view = combo.view() if isinstance(combo, QComboBox) else None
        if view is None or not view.isVisible():
            return False
        if not isinstance(obj, QWidget):
            return False
        for candidate in (view, view.parentWidget()):
            if candidate is not None and (obj is candidate or candidate.isAncestorOf(obj)):
                return True
        return False

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Wheel:
            if self._inside_open_popup(obj):
                return False
            return True
        return super().eventFilter(obj, ev)


def disable_selector_wheel(widget):
    """屏蔽单个选择控件的悬停滚轮误改（统一事件过滤器方式）。"""
    widget.installEventFilter(_WheelGuard(widget, widget))


def disable_scroll_on_selectors(root):
    """屏蔽窗口/对话框下所有日期/时间/数值/下拉控件的悬停滚轮误改。"""
    for w in root.findChildren(QComboBox):
        disable_selector_wheel(w)
    for w in root.findChildren(QAbstractSpinBox):
        disable_selector_wheel(w)

def _font_scale_factor():
    return get_setting(QSettings(INI_PATH, INI_FORMAT), "font_scale") / 100.0

def scaled_size(base: int) -> int:
    return int(base * _font_scale_factor())

def fs(base: int) -> int:
    """字号按 font_scale 缩放（px）：100% 时等于 base，最小 7px。"""
    return max(7, int(base * _font_scale_factor()))

def font_aware_min_width(widget, sample_text: str, padding: int = 16) -> int:
    fm = widget.fontMetrics()
    w = fm.horizontalAdvance(sample_text) + padding
    if hasattr(widget, "calendarPopup"):
        w += 24
    return w


def progress_log_line(prefix, cur, total, connect_text="连接数据源..."):
    """下载进度→一行日志文字；不需要回报时返回空串。

    统一分钟线/日线/维护的 '# 进度条' 复制粘贴（4 份 → 1 份）。
    """
    if cur < 0:
        return f"[{prefix}] {connect_text} ({-cur}%)"
    step = max(total // 20, 1)
    if total > 0 and (cur % step == 0 or cur == total):
        pct = cur * 100 // total
        bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
        return f"[{prefix}] [{bar}] {pct:3d}% {cur}/{total}"
    return ""
