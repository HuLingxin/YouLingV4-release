# -*- coding: utf-8 -*-
"""流式布局：子项按宽度从左到右排，放不下自动换到下一行。

用于左栏顶部状态行——宽屏时 eltdx/检测/数据/设置/定时调度/任务配置 一行排开，
左栏拖窄时后面的项自动换到下一行，避免文字被裁切。改编自 Qt 官方 FlowLayout 示例。
"""
from PyQt5.QtCore import QPoint, QRect, QSize, Qt
from PyQt5.QtWidgets import QLayout, QWidget, QSizePolicy


class FlowLayout(QLayout):
    def __init__(self, parent=None, margin=0, spacing=-1):
        super().__init__(parent)
        self._items = []
        self._hspacing = spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _spacing(self):
        if self._hspacing >= 0:
            return self._hspacing
        return super().spacing()

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        left, top, right, bottom = m.left(), m.top(), m.right(), m.bottom()
        x = rect.x() + left
        y = rect.y() + top
        line_h = 0
        sp = self._spacing()
        for item in self._items:
            hint = item.sizeHint()
            w, h = hint.width(), hint.height()
            next_x = x + w + sp
            if next_x - sp > rect.right() + 1 - right and line_h > 0:
                x = rect.x() + left
                y = y + line_h + sp
                next_x = x + w + sp
                line_h = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), QSize(w, h)))
            x = next_x
            line_h = max(line_h, h)
        return y + line_h - rect.y() + bottom


class FlowContainer(QWidget):
    """承载 FlowLayout 的容器：按当前宽度自算高度并锁定。

    QBoxLayout/分割器对子项 heightForWidth 的传递并不总可靠，这里在 resizeEvent
    里直接用 heightForWidth(width) 设定固定高度，保证窄宽换行后高度正确撑开。
    """

    def __init__(self, parent=None, margin=0, spacing=-1):
        super().__init__(parent)
        self._flow = FlowLayout(self, margin=margin, spacing=spacing)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)

    def flow(self):
        return self._flow

    def resizeEvent(self, event):
        super().resizeEvent(event)
        h = self._flow.heightForWidth(self.width())
        if h != self.minimumHeight() or h != self.maximumHeight():
            self.setMinimumHeight(h)
            self.setMaximumHeight(h)
