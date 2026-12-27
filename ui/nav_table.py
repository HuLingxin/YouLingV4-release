# -*- coding: utf-8 -*-
"""中栏/弹窗里各股票的表格导航控件（滚轮滚动、Ctrl+滚轮换股、回车看 K 线）。

放在独立模块是为了让 `ui.main_window`、`ui.turnover_view`、`ui.daily_push_panel`
共用同一个实现，又不互相 import 成环。
"""
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QTableWidget, QTableWidgetItem


class NumericItem(QTableWidgetItem):
    """带上数值的单元格：表头排序时按真实值比较，而不是按文本。"""

    def __init__(self, text, value):
        super().__init__(text)
        self._value = value

    def __lt__(self, other):
        if isinstance(other, NumericItem):
            return self._value < other._value
        return super().__lt__(other)


# 表头文字属于这些的列，排序时按数值而不是文本
NUMERIC_HEADERS = {"编号", "代码", "涨幅%", "三日收益", "三日涨跌幅",
                   "评分", "成交额", "涨跌幅", "区间涨跌幅",
                   # 成交排行表
                   "排名", "现价", "涨跌幅%", "区间成交额(亿)", "区间涨跌幅%", "股票数"}


def parse_number(text):
    """单元格文本 → 可比较的数值（去掉 %、+、千分位）；转不了返回 None。"""
    s = str(text or "").strip().replace(",", "").replace("%", "").replace("＋", "")
    if not s or s in ("—", "--", "-", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def numericize_column(table, col: int, missing: float = -1e9) -> None:
    """把某列换成 NumericItem，保留文本、UserRole、对齐与红绿配色。"""
    for r in range(table.rowCount()):
        it = table.item(r, col)
        if it is None:
            continue
        val = parse_number(it.text())
        new = NumericItem(it.text(), val if val is not None else missing)
        new.setTextAlignment(it.textAlignment() or Qt.AlignCenter)
        try:
            role = it.data(Qt.UserRole)
            if role is not None:
                new.setData(Qt.UserRole, role)
            new.setForeground(it.foreground())
            new.setBackground(it.background())
        except Exception:
            pass
        table.setItem(r, col, new)


def finish_table_fill(table, numeric_cols=None) -> None:
    """填充结束后：数值列转 NumericItem，再打开表头点击排序（保持填充顺序）。"""
    if numeric_cols is None:
        numeric_cols = []
        for c in range(table.columnCount()):
            item = table.horizontalHeaderItem(c)
            if item is not None and item.text() in NUMERIC_HEADERS:
                numeric_cols.append(c)
    for c in numeric_cols:
        numericize_column(table, c)
    # 先清掉排序指示器再打开排序，否则会立刻按第 0 列重排、打乱自然顺序
    table.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
    table.setSortingEnabled(True)


class _NavTable(QTableWidget):
    """滚轮 = 只滚动列表（选中行不动）；Ctrl+滚轮 = 逐只换选中并联动 K 线。

    - 滚轮：选中行保持在原来的股票上，列表整体上下滑动（不会误换股票）
    - Ctrl + 滚轮：逐只移动选中行，发出 navPreview 让右侧 K 线跟着换
    - ↑ / ↓：逐只移动选中行（不自动打开）
    - 回车 / →：发出 navActivated，打开当前选中行股票
    """

    navActivated = pyqtSignal(object, int)      # (table, row) 回车/→ 打开
    navPreview = pyqtSignal(object, int)        # (table, row) Ctrl+滚轮换选中并联动

    _WHEEL_UNIT = 120

    def __init__(self, rows: int = 0, cols: int = 0, parent=None):
        super().__init__(rows, cols, parent)
        self._wheel_acc = 0

    def step_row(self, step: int) -> None:
        n = self.rowCount()
        if n <= 0:
            return
        cur = self.currentRow()
        if cur < 0:
            cur = 0 if step > 0 else n - 1
        else:
            cur = max(0, min(n - 1, cur + step))
        # 明确走 selectionModel：有的主题/焦点状态下只 setCurrentCell 不会重绘蓝条
        self.setCurrentCell(cur, max(0, self.currentColumn()))
        self.selectRow(cur)
        try:
            from PyQt5.QtCore import QItemSelectionModel
            idx = self.model().index(cur, 0)
            self.selectionModel().setCurrentIndex(
                idx, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        except Exception:
            pass
        item = self.item(cur, 0)
        if item is not None:
            self.scrollToItem(item)

    def wheelEvent(self, event):
        ad = event.angleDelta()
        pd = event.pixelDelta()
        # 兼容：有的鼠标/驱动 Ctrl+滚轮 只给横滚分量（x），y 为 0
        dy = ad.y() or pd.y() or ad.x() or pd.x()
        if not (event.modifiers() & Qt.ControlModifier):
            self._wheel_acc = 0
            super().wheelEvent(event)        # 普通滚动：选中行不动，列表整体滑动
            return
        if not dy or self.rowCount() <= 0:
            super().wheelEvent(event)
            return
        if ad.y() or pd.y():
            if not ad.y():
                dy *= 8                      # 触控板像素级滚动
        # 纯横滚分量：单位同样是 120/格，保持原值
        self._wheel_acc += int(dy)
        moved = False
        while abs(self._wheel_acc) >= self._WHEEL_UNIT:
            forward = self._wheel_acc < 0
            self._wheel_acc += self._WHEEL_UNIT if forward else -self._WHEEL_UNIT
            self.step_row(1 if forward else -1)
            moved = True
        if moved:
            self.setFocus()
            row = self.currentRow()
            if row >= 0:
                self.navPreview.emit(self, row)
        event.accept()

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Down:
            self.step_row(1)
            return
        if key == Qt.Key_Up:
            self.step_row(-1)
            return
        if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Right):
            row = self.currentRow()
            if row >= 0:
                self.navActivated.emit(self, row)
            return
        super().keyPressEvent(event)
