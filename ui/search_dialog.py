# -*- coding: utf-8 -*-
"""搜索股票弹窗：代码 / 名称 / 拼音首字母模糊匹配，支持键盘上下键+回车、右键自选。"""
from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLineEdit, QListWidget, QLabel, QMenu
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeyEvent
from ui.utils import fs


class SearchDialog(QDialog):
    def __init__(self, parent, provider, on_stock_selected, stock_data=None, is_dark=True,
                 on_toggle_watchlist=None, watchlist_contains=None):
        super().__init__(parent)
        self.setWindowTitle("搜索股票")
        self.resize(400, 440)
        self._provider = provider
        self._on_stock_selected = on_stock_selected
        self._on_toggle_watchlist = on_toggle_watchlist
        self._watchlist_contains = watchlist_contains
        self._stock_data = stock_data if stock_data is not None else []
        self._is_dark = is_dark
        self._init_ui()
        if stock_data is not None:
            self._status.setText(f"已加载 {len(stock_data)} 只股票")
            self._input.setFocus()
        else:
            self._load_stocks()

    def _init_ui(self):
        if self._is_dark:
            bg = "#0d1117"; fg = "#c9d1d9"; border = "#30363d"
            sel_bg = "#1f6feb"; stat_fg = "#8b949e"
        else:
            bg = "#ffffff"; fg = "#24292f"; border = "#d0d7de"
            sel_bg = "#0969da"; stat_fg = "#656d76"

        lay = QVBoxLayout(self)
        self._input = QLineEdit()
        self._input.setPlaceholderText("输入代码 / 名称 / 首字母...")
        self._input.setStyleSheet(
            f"QLineEdit {{ padding: 10px; font-size: {fs(16)}px; border: 1px solid {border};"
            f" border-radius: 4px; background: {bg}; color: {fg}; }}"
        )
        self._input.textChanged.connect(self._on_filter)
        self._input.returnPressed.connect(self._on_enter)
        lay.addWidget(self._input)

        self._list = QListWidget()
        self._list.setStyleSheet(
            f"QListWidget {{ background: {bg}; color: {fg}; border: none; font-size: {fs(15)}px; }}"
            f"QListWidget::item {{ padding: 8px 10px; }}"
            f"QListWidget::item:selected {{ background: {sel_bg}; color: #fff; }}"
        )
        self._list.itemDoubleClicked.connect(self._on_select)
        self._list.itemClicked.connect(self._on_select)  # 单击也选中
        self._list.setContextMenuPolicy(Qt.CustomContextMenu)
        self._list.customContextMenuRequested.connect(self._on_context_menu)
        lay.addWidget(self._list)

        self._status = QLabel("")
        self._status.setStyleSheet(f"color: {stat_fg}; font-size: {fs(12)}px; padding: 4px 10px;")
        lay.addWidget(self._status)

        # 键盘导航：上下键在列表中移动
        # 注意：过滤器必须等 _input 与 _list 都建好后再装。旧实现把
        # _input.installEventFilter(self) 放在 _list 创建之前，而 addWidget 会同步
        # 派发 ParentChange/Polish/StyleChange 等事件，eventFilter 里裸读 self._list
        # 就抛 AttributeError —— 每开一次搜索框往 logs/crash.log 记一条
        # "'SearchDialog' object has no attribute '_list'"（累计 180 条）。
        self._list.installEventFilter(self)
        self._input.installEventFilter(self)

    def eventFilter(self, obj, event):
        """输入框 ↑/↓ 移动列表当前行；列表回车选中。

        健壮性：非按键事件直接放行，_input/_list 一律用 getattr 取（缺失即安全退出）。
        原因见 _init_ui() 末尾：构造期事件早于部件创建，旧实现在这里裸读 self._list
        会抛 AttributeError 并被全局钩子记进 crash.log。
        """
        if event.type() != QKeyEvent.KeyPress:
            return super().eventFilter(obj, event)
        lst = getattr(self, "_list", None)
        if obj is getattr(self, "_input", None):
            if lst is None:      # 构造期：列表还没建好，方向键不处理
                return super().eventFilter(obj, event)
            if event.key() == Qt.Key_Down:
                self._move_selection(1)
                return True
            if event.key() == Qt.Key_Up:
                self._move_selection(-1)
                return True
            return False
        if lst is not None and obj is lst:
            if event.key() == Qt.Key_Return or event.key() == Qt.Key_Enter:
                item = lst.currentItem()
                if item:
                    self._on_select(item)
                return True
        return super().eventFilter(obj, event)

    def _on_enter(self):
        """输入框中回车：优先选中列表当前行，无当前行时取第一项。"""
        item = self._list.currentItem()
        if item is None and self._list.count() > 0:
            item = self._list.item(0)
        if item:
            self._on_select(item)

    def _move_selection(self, delta):
        """输入框中按 ↑/↓：移动列表当前行并滚动到可见。"""
        count = self._list.count()
        if count <= 0:
            return
        row = self._list.currentRow()
        if row < 0:
            row = 0 if delta > 0 else count - 1
        else:
            row = max(0, min(count - 1, row + delta))
        self._list.setCurrentRow(row)
        item = self._list.currentItem()
        if item is not None:
            self._list.scrollToItem(item)

    def _load_stocks(self):
        try:
            from pypinyin import lazy_pinyin
            stock_list = self._provider.get_stock_list()
            name_map = self._provider.get_stock_name_map()
            self._stock_data = []
            for code, _ in stock_list:
                name = name_map.get(code, "")
                initials = "".join([s[0].lower() for s in lazy_pinyin(name) if s]).lower()
                self._stock_data.append((code, name, initials))
            cnt = len(self._stock_data)
            self._status.setText(f"已加载 {cnt} 只股票，支持拼音搜索")
        except ImportError:
            stock_list = self._provider.get_stock_list()
            name_map = self._provider.get_stock_name_map()
            self._stock_data = []
            for code, _ in stock_list:
                name = name_map.get(code, "")
                self._stock_data.append((code, name, ""))
            cnt = len(self._stock_data)
            self._status.setText(f"已加载 {cnt} 只股票 (pip install pypinyin 可支持拼音搜索)")

    def _on_filter(self, text):
        self._list.clear()
        if not text or not text.strip():
            return
        qtext = text.strip().lower()
        results = []
        for code, name, initials in self._stock_data:
            if qtext in code or qtext in name.lower() or (initials and qtext in initials):
                results.append((code, name))
            if len(results) >= 30:
                break
        for code, name in results:
            self._list.addItem(f'{code}  {name}')
        if results:
            self._list.setCurrentRow(0)

    def _item_parts(self, item):
        text = (item.text() or "").strip()
        parts = text.split()
        code = parts[0] if parts else ""
        name = parts[1] if len(parts) > 1 else ""
        return code, name

    def _watch_label(self, code, name):
        inside = False
        if callable(self._watchlist_contains):
            try:
                inside = bool(self._watchlist_contains(code))
            except Exception:
                inside = False
        label = "删除自选" if inside else "加入自选"
        if name:
            label += f" [{name}]"
        return label

    def _on_context_menu(self, pos):
        item = self._list.itemAt(pos)
        if item is None:
            return
        code, name = self._item_parts(item)
        if len(code) != 6:
            return
        menu = QMenu(self._list)
        act = menu.addAction(self._watch_label(code, name))
        if menu.exec_(self._list.mapToGlobal(pos)) is act:
            if callable(self._on_toggle_watchlist):
                self._on_toggle_watchlist(code, name)

    def _on_select(self, item):
        if item is None:
            return
        code, name = self._item_parts(item)
        if code and len(code) == 6:
            self.accept()
            self._on_stock_selected(code, name)
