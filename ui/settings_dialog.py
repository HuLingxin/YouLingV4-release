# -*- coding: utf-8 -*-
"""设置弹窗（原 ui/main_window.py 内的 SettingsDialog）。

独立成模块的目的只是给主窗口瘦身：主窗口原先一个文件同时装「主窗口 + 设置弹窗 +
各后台 Worker」，拆分后本文件只管设置这一件事。
ui.main_window 仍再导出 SettingsDialog，既有调用点与测试无需改动。
"""
import json

from PyQt5.QtCore import Qt, QSize, QRect, pyqtSignal
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSpinBox, QTabWidget,
    QListWidget, QListWidgetItem, QStackedWidget,
    QStyledItemDelegate, QTableWidget, QTableWidgetItem, QTextEdit,
    QVBoxLayout, QWidget,
)

from config import APP_VERSION, ROOT_DIR
from domain import net_egress
from engine import Scanner, FearGreedEngine
from engine import autostart
from engine.app_settings import (NET_MODE_KEY, NET_PROXY_KEY,
                                 apply_network_config)
from ui.fieldset import FieldsetGroupBox
from ui.safe_worker import SafeWorker
from ui.theme import _tokens as theme_tokens
from ui.utils import scaled_size, fs, disable_scroll_on_selectors
from ui.settings_schema import get_setting
# 设置页「网络」分组的出口模式下拉：(显示文案, domain/net_egress 的模式值)
# 四种模式的含义见 domain/net_egress.py 顶部注释；「自动」为默认档。
_NET_MODE_ITEMS = (
    ("自动（推荐）", net_egress.MODE_AUTO),
    ("直连", net_egress.MODE_DIRECT),
    ("跟随系统代理", net_egress.MODE_SYSTEM),
    ("自定义代理", net_egress.MODE_MANUAL),
)


def mask_secret(text) -> str:
    """密钥显示遮罩：只留最后 4 位，其余打码（不改变真实值）。"""
    s = str(text or "")
    if not s:
        return ""
    if len(s) <= 4:
        return "••••"
    return "••••••" + s[-4:]


class _SecretDelegate(QStyledItemDelegate):
    """Key / Token 列：平时画遮罩文本；双击进入编辑时仍是真实值（item 文本不变）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.reveal = False

    def set_reveal(self, on):
        self.reveal = bool(on)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if not self.reveal:
            option.text = mask_secret(option.text)


class _FuyaoKeyTestWorker(SafeWorker):
    """「测试 Key」：在后台向同花顺发一个只读快照请求，验证 Key 是否可用。"""

    sig_done = pyqtSignal(object)

    def __init__(self, key, parent=None):
        super().__init__(parent)
        self._key = str(key or "")

    def _run(self):
        try:
            from engine.concept import fuyao
            client = fuyao.FuyaoClient(api_key=self._key, logger=lambda m: None)
            rows = client.stock_snapshot(thscodes=["600519.SH"])
            self.sig_done.emit({"ok": bool(rows),
                                "detail": "同花顺接口可用" if rows else "接口返回空数据"})
        except Exception as e:
            self.sig_done.emit({"ok": False, "detail": str(e)[:200]})


class _PushTestWorker(SafeWorker):
    """「发送测试推送」：给每个非空 Token 发一条测试消息。"""

    sig_done = pyqtSignal(object)

    def __init__(self, tokens, parent=None):
        super().__init__(parent)
        self._tokens = list(tokens or [])

    def _run(self):
        try:
            from engine.push_engine import send_push
        except Exception as e:
            self.sig_done.emit({"ok": 0, "total": len(self._tokens), "error": str(e)})
            return
        ok = 0
        for tok in self._tokens:
            try:
                if send_push(tok, "有灵选股 · 测试推送",
                             "这是一条来自设置页的测试消息；看到它说明推送渠道可用。",
                             template="markdown"):
                    ok += 1
            except Exception:
                pass
        self.sig_done.emit({"ok": ok, "total": len(self._tokens)})


class _TabsCompat:
    """兼容层：保留旧 QTabWidget 的最小 API（旧代码/测试用），实际是左侧导航+右侧栈。"""

    def __init__(self, dlg):
        self._dlg = dlg

    def count(self):
        return self._dlg._stack.count()

    def tabText(self, i):
        it = self._dlg._nav_list.item(i)
        return it.text() if it is not None else ""

    def currentIndex(self):
        return self._dlg._stack.currentIndex()

    def setCurrentIndex(self, i):
        if 0 <= i < self.count():
            self._dlg._nav_list.setCurrentRow(i)
            self._dlg._stack.setCurrentIndex(i)

    def widget(self, i):
        return self._dlg._stack.widget(i)


class _HintBadge(QPushButton):
    """标签后的圆形小问号：悬停短说明 tooltip，点击弹完整说明（可选中复制）。"""

    def __init__(self, text, parent=None):
        super().__init__("?", parent)
        self._hint_text = str(text or "")
        self.setFixedSize(scaled_size(16), scaled_size(16))
        self.setCursor(Qt.WhatsThisCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.setAccessibleName("设置说明")
        self.setAccessibleDescription(self._hint_text)
        self.setStyleSheet(
            "QPushButton { padding: 0; border: 1px solid #8b949e; border-radius: 8px; "
            "color: #9aa4af; font-size: 11px; background: transparent; }"
            "QPushButton:hover { border-color: #58a6ff; color: #58a6ff; }")
        # QToolTip 不会自动换行：按 32 字折一下，避免一长条
        tip = "\n".join(self._hint_text[i:i + 32]
                         for i in range(0, len(self._hint_text), 32))
        self.setToolTip(tip)
        self.clicked.connect(self._show_full)

    def _show_full(self):
        if self._hint_text:
            QMessageBox.information(self.window(), "设置说明", self._hint_text)


class _SwitchCheckBox(QCheckBox):
    """轻量布尔开关：36x20 轨道+圆点，仍具备 QCheckBox 的 isChecked/setChecked/信号。"""
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setMinimumHeight(scaled_size(24))
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet("QCheckBox::indicator { width: 0px; height: 0px; }")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.palette()
        try:
            _tp = self.window()._tokens_now()
            _on, _off = QColor(_tp["primary"]), QColor(_tp["border_strong"])
            _knob, _text = QColor(_tp["surface"]), QColor(_tp["text"])
        except Exception:
            _on, _off = pal.highlight().color(), pal.mid().color()
            _knob, _text = pal.base().color(), pal.windowText().color()
        tw, th = scaled_size(36), scaled_size(20)
        y = (self.height() - th) // 2
        track = QRect(0, y, tw, th)
        p.setPen(Qt.NoPen)
        p.setBrush(_on if self.isChecked() else _off)
        p.drawRoundedRect(track, th // 2, th // 2)
        d = th - 4
        x = tw - d - 2 if self.isChecked() else 2
        p.setBrush(_knob)
        p.drawEllipse(QRect(x, y + 2, d, d))
        p.setPen(_text)
        p.drawText(QRect(tw + 8, 0, max(0, self.width() - tw - 8), self.height()),
                   Qt.AlignVCenter | Qt.AlignLeft, self.text())


class SettingsDialog(QDialog):
    """分类设置弹窗 — QTabWidget 六大标签页。"""

    def __init__(self, main_window, parent=None, initial_tab=""):
        super().__init__(parent or main_window)
        self._mw = main_window
        self._s = main_window._settings
        self._initial_tab = str(initial_tab or "")
        # 旧标签名兼容（改名后旧调用/旧代码仍能跳到对应页）
        self._initial_tab = {
            "更新": "更新", "启动与更新": "更新", "启动": "通用",
            "数据源": "通用", "数据源与性能": "通用", "数据与网络": "通用",
            "选股范围": "选股", "策略参数": "选股", "选股与策略": "选股",
            "K线图表": "通用", "外观": "通用", "显示": "通用", "外观与图表": "通用",
            "推送通知": "通知", "推送": "通知",
        }.get(self._initial_tab, self._initial_tab)
        self.setWindowTitle("设置")
        self._restore_dialog_size()
        self._init_ui()
        disable_scroll_on_selectors(self)
        if self._initial_tab:
            for idx in range(self._tabs.count()):
                if self._tabs.tabText(idx) == self._initial_tab:
                    self._tabs.setCurrentIndex(idx)
                    break
        self._load()
        self._after_load_dirty_state()
        self._refresh_setting_badges()
        try:
            main_window.sig_detect_finished.connect(self._refresh_setting_badges)
        except Exception:
            pass
        main_window._update_dialog = self
        self.finished.connect(lambda _result: self._save_dialog_size())
        self.finished.connect(lambda _result: setattr(main_window, "_update_dialog", None))


    def _sync_scheduler_filters(self):
        """同步选股范围和分时段策略到定时调度器。"""
        if not self.scheduler:
            return
        prefixes = self._build_prefixes()
        self.scheduler.set_prefixes(prefixes)
        exclude_st = not get_setting(self._settings, "inc_st")
        exclude_xst = not get_setting(self._settings, "inc_xst")
        self.scheduler.set_st_filter(exclude_st, exclude_xst)
        # 同步每个任务的策略
        for task_id in ["data_sync", "post_market", "intraday_scan", "intraday_push"]:
            sname = self._settings.value(f"task/{task_id}/strategy", "")
            if sname and sname in self._strategies:
                self.scheduler.set_task_strategy(task_id, sname)
                self.scheduler.strategy = self._strategies[sname]

    # ── 布局辅助：统一 4/8 栅格 / 滚动容器 / 按钮样式（取值见 ui.theme._tokens）──

    def _tokens_now(self):
        """当前主题的语义色表。"""
        return theme_tokens.palette(get_setting(self._s, "theme") == "深色")

    def _new_group(self, title):
        """新建字段集分组并登记，供 _style_settings_groups 统一描色。"""
        grp = FieldsetGroupBox(title, compact=True, flat=True)
        self._groups.append(grp)
        return grp

    def _page_layout(self, page):
        """标签页统一内边距与行距；内容随后由 _add_scroll_tab 包进滚动区。"""
        lay = QVBoxLayout(page)
        m = scaled_size(theme_tokens.SPACE["md"])
        lay.setContentsMargins(m, m, m, m)
        lay.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        return lay

    def _add_scroll_tab(self, page, title):
        """加一页：左侧文字导航 + 右侧 QStackedWidget(滚动区)；附一句话说明+本地状态徽章。"""
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setWidget(page)
        sa.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._stack.addWidget(sa)
        _it = QListWidgetItem(title)
        _it.setSizeHint(QSize(0, scaled_size(40)))
        self._nav_list.addItem(_it)
        self._add_page_header(page, title)

    def _on_settings_nav_changed(self, idx):
        if idx is not None and idx >= 0:
            self._stack.setCurrentIndex(idx)
            self._fill_sub_nav(idx)

    def _fill_sub_nav(self, cat_idx):
        """一级分类切换 → 中间二级导航跟着换；默认选第一项。"""
        titles = getattr(self, "_sub_titles", [])
        if cat_idx < 0 or cat_idx >= len(titles):
            return
        self._sub_nav.blockSignals(True)
        self._sub_nav.clear()
        for title in titles[cat_idx]:
            self._sub_nav.addItem(QListWidgetItem(title))
        self._sub_nav.blockSignals(False)
        if self._sub_nav.count():
            self._sub_nav.setCurrentRow(0)
            self._on_settings_subnav_changed(0)

    def _on_settings_subnav_changed(self, row):
        if row is None or row < 0:
            return
        stacks = getattr(self, "_sub_stacks", [])
        idx = self._stack.currentIndex()
        if idx < 0 or idx >= len(stacks):
            return
        ss = stacks[idx]
        if row < ss.count():
            ss.setCurrentIndex(row)

    def _add_page_header(self, page, title):
        """页首：一句话说明 + 本地状态徽章（只读本机状态，不联网）。"""
        lay = page.layout()
        if lay is None:
            return
        row = QHBoxLayout()
        left = QVBoxLayout()
        left.setSpacing(scaled_size(theme_tokens.SPACE["xs"]))
        ttl = QLabel(title)
        ttl.setStyleSheet(f"font-size:{fs(20)}px; font-weight:bold; color:{self._tokens_now()['text']};")
        ttl.setToolTip(self._PAGE_DESC.get(title, ""))
        left.addWidget(ttl)
        left.addStretch(0)
        row.addLayout(left, 1)
        badge = QLabel("")
        badge.setObjectName("settingsPageBadge")
        badge.setAlignment(Qt.AlignRight | Qt.AlignTop)
        try:
            _tp = self._tokens_now()
            badge.setStyleSheet(
                f"padding: 2px 10px; border: 1px solid {_tp['border']}; border-radius: 10px; "
                f"background: {_tp['surface']}; color: {_tp['text_muted']}; font-size: {fs(12)}px;")
        except Exception:
            pass
        row.addWidget(badge)
        lay.insertLayout(0, row)
        self._page_badges[title] = badge
        badge.setVisible(False)   # 右上角描边胶囊太突兀：状态改回行内显示（P 后续）

    _PAGE_DESC = {
        "数据源": "选数据从哪来、用哪个数据引擎；改完点「保存」生效。",
        "选股与策略": "选股范围和各策略的参数；参数改动从下一次扫描起生效。",
        "显示": "字体、主题、复权与 K 线图的显示选项，只影响本机显示。",
        "推送": "推送渠道、Token 与 K 线图附件的设置。",
        "启动与更新": "开机启动、窗口行为与程序版本更新。",
        "通用": "开机启动与窗口行为。",
        "数据与网络": "行情数据从哪里来、数据源 Key 与网络出口。",
        "选股": "选股范围与策略参数。",
        "外观与图表": "主题、字体与 K 线图显示。",
        "通知": "推送渠道与 K 线图附件。",
        "更新": "版本信息与程序更新。",
    }

    def _settings_page_badge_text(self, title):
        try:
            if title == "通用":
                ds = get_setting(self._s, "data_source")
                at = getattr(self._mw, "_src_detect_done_at", None)
                tt = at.strftime("%H:%M") if at is not None else "—"
                return f"当前 {ds} · 最近检测 {tt}"
            if title == "数据与网络":
                ds = get_setting(self._s, "data_source")
                at = getattr(self._mw, "_src_detect_done_at", None)
                tt = at.strftime("%H:%M") if at is not None else "—"
                return f"当前 {ds} · 最近检测 {tt}"
            if title == "外观与图表":
                return (f"主题 {get_setting(self._s, 'theme')} · "
                        f"字体 {get_setting(self._s, 'font_scale')}%")
            if title == "选股":
                n = sum(1 for k in ("inc_sh", "inc_sz", "inc_cy", "inc_kc", "inc_st", "inc_xst")
                        if get_setting(self._s, k))
                return f"已选 {n} 个板块范围"
            if title == "通知":
                on = get_setting(self._s, "push_image_enabled")
                return f"K线图附件 {'开' if on else '关'}"
            if title == "更新":
                return f"当前版本 {APP_VERSION}"
        except Exception:
            return ""
        return ""

    def _refresh_setting_badges(self, *_args):
        for title, lbl in getattr(self, "_page_badges", {}).items():
            try:
                lbl.setText(self._settings_page_badge_text(title))
            except Exception:
                pass

    _ROW_HINTS = {
        "TDX路径": "本地通达信日线数据所在目录。换机器或移动目录后请重新选择。",
        "数据引擎": "行情/日线读取的数据源；默认 Eltdx（旧版 TDX 通道已弃用，会自动迁移）。",
        "性能模式": "下载/维护的并发档位；「自动」按 CPU 核数选低/中/高。",
        "出口模式": "联网时走哪条网络出口：自动 / 直连 / 跟随系统代理 / 自定义代理。",
        "代理地址": "仅在「出口模式 = 自定义代理」时生效，例如 http://127.0.0.1:7890",
        "字体缩放": "界面字体的缩放百分比，保存后立即生效。",
        "主题颜色": "浅色 / 深色界面配色，保存后立即生效。",
        "复权模式": "K 线与扫描使用的复权方式：前复权 / 后复权 / 不复权。",
        "显示根数": "K 线图一次显示多少根：数字、「全部」或留空 = 默认。",
        "启动方式": "开机自启动后：最小化到托盘，或直接显示主窗口。",
        "更新令牌": "只读的 GitHub 更新令牌，用来检查公开仓最新版本；可留空。",
        "四大指数刷新间隔": "仅盘中：多久拉一次四大指数报价与涨跌家数；默认 10 分钟。",
        "Top5概念刷新间隔": "仅盘中：多久生成一次 Top5 概念快照；默认 2 分钟。",
        "贪恐指数检查间隔": "只改检查节拍；10:30 / 11:30 / 13:30 / 14:30 固定计算时点不变。",
        "数据源状态灯检测间隔": "多久检查一次数据源连接状态；默认 60 分钟。",
    }

    def _hint_label(self, text, hint=None):
        """标签 + 标签后的圆形 ? 角标（放在控件前面）。"""
        key = str(text).strip().rstrip(":：")
        h = hint if hint is not None else self._ROW_HINTS.get(key, "")
        box = QWidget()
        box.setMinimumWidth(scaled_size(170))   # 统一标签列宽，让右侧控件左边缘对齐
        hb = QHBoxLayout(box)
        hb.setContentsMargins(0, 0, 0, 0)
        hb.setSpacing(scaled_size(theme_tokens.SPACE["xs"]))
        hb.addWidget(QLabel(text))
        if h:
            hb.addWidget(_HintBadge(h))
        hb.addStretch(1)
        return box

    def _form(self):
        """分组内表单：行距 8、标签列距 16，与数据维护页一致。"""
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(scaled_size(theme_tokens.SPACE["md"]))
        form.setVerticalSpacing(scaled_size(theme_tokens.SPACE["xs"]))
        return form

    def _dialog_btn_qss(self, primary=False):
        """设置页按钮样式（与数据维护页/主界面同一套 token）。"""
        p = self._tokens_now()
        r = theme_tokens.RADIUS
        size = fs(theme_tokens.FONT["base"])
        if primary:
            return (
                f"QPushButton {{ background: {p['primary']}; color: {p['on_primary']}; "
                f"border: 1px solid {p['primary_hover']}; border-radius: {r}px; "
                f"padding: 0 16px; font-size: {size}px; font-weight: bold; }}"
                f"QPushButton:hover {{ background: {p['primary_hover']}; }}"
                f"QPushButton:disabled {{ background: {p['surface_raised']}; "
                f"color: {p['border_disabled']}; border: 1px solid {p['border']}; }}"
            )
        return (
            f"QPushButton {{ background: {p['surface_raised']}; color: {p['text']}; "
            f"border: 1px solid {p['border_strong']}; border-radius: {r}px; "
            f"padding: 0 12px; font-size: {size}px; }}"
            f"QPushButton:hover {{ background: {p['hover']}; }}"
            f"QPushButton:disabled {{ background: {p['surface']}; color: {p['text_muted']}; "
            f"border: 1px solid {p['border_disabled']}; }}"
        )

    def _init_ui(self):
        self._groups = []
        pad = scaled_size(theme_tokens.SPACE["md"])
        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(pad, pad, pad, pad)
        main_lay.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        # 顶部搜索：输入关键词 → 跳到匹配的分组（P0）
        search_row = QHBoxLayout()
        search_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("搜索设置（如：字体、Key、推送、性能）…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._on_settings_search)
        search_row.addWidget(self._search_edit, 1)
        self._show_secrets_check = QCheckBox("显示密钥")
        self._show_secrets_check.setToolTip(
            "默认把 Key / Token 显示为 ••••（不动真实值）；勾上才显示明文，方便核对")
        self._show_secrets_check.toggled.connect(self._on_show_secrets_toggled)
        search_row.addWidget(self._show_secrets_check)
        main_lay.addLayout(search_row)
        self._search_info = QLabel("")
        self._search_info.setVisible(False)
        self._search_info.setWordWrap(True)
        main_lay.addWidget(self._search_info)
        # P1-B：左侧文字导航 + 右侧 QStackedWidget（不再 QTabWidget）
        self._page_badges = {}
        nav_body = QHBoxLayout()
        nav_body.setSpacing(scaled_size(theme_tokens.SPACE["md"]))
        self._nav_list = QListWidget()
        self._nav_list.setObjectName("settingsNavList")
        self._nav_list.setFixedWidth(scaled_size(160))
        self._nav_list.setFocusPolicy(Qt.NoFocus)
        self._nav_list.currentRowChanged.connect(self._on_settings_nav_changed)
        _ntp = self._tokens_now()
        self._nav_list.setStyleSheet(
            f"QListWidget {{ background: transparent; border: none; font-size: {fs(16)}px; outline: 0; }}"
            f"QListWidget::item {{ padding: 8px 14px; border-left: 3px solid transparent; color: {_ntp['text']}; }}"
            f"QListWidget::item:hover {{ background: {_ntp['hover']}; }}"
            f"QListWidget::item:selected {{ background: {_ntp['surface_raised']}; color: {_ntp['primary']}; "
            f"border-left: 3px solid {_ntp['primary']}; font-weight: bold; }}"
        )
        nav_body.addWidget(self._nav_list)
        self._sub_nav = QListWidget()
        self._sub_nav.setObjectName("settingsSubNavList")
        self._sub_nav.setFixedWidth(scaled_size(190))
        self._sub_nav.setFocusPolicy(Qt.NoFocus)
        self._sub_nav.currentRowChanged.connect(self._on_settings_subnav_changed)
        self._sub_nav.setStyleSheet(
            f"QListWidget {{ background: transparent; border: none; font-size: {fs(14)}px; outline: 0; }}"
            f"QListWidget::item {{ padding: 6px 10px; border-radius: 6px; color: {_ntp['text']}; }}"
            f"QListWidget::item:hover {{ background: {_ntp['hover']}; }}"
            f"QListWidget::item:selected {{ background: {_ntp['surface_raised']}; color: {_ntp['text']}; }}"
        )
        nav_body.addWidget(self._sub_nav)
        self._stack = QStackedWidget()
        nav_body.addWidget(self._stack, 1)
        self._sub_defs = {}
        main_lay.addLayout(nav_body, 1)
        self._tabs = _TabsCompat(self)

        # --- Tab1: 数据源与性能 ---
        tab1 = QWidget()
        t1 = self._page_layout(tab1)

        self._conn_group = self._new_group("数据连接")
        conn_form = self._form()
        self._tdx_path_edit = QLineEdit()
        browse_btn = QPushButton("...")
        browse_btn.setFixedWidth(scaled_size(36))
        browse_btn.setStyleSheet(self._dialog_btn_qss())
        browse_btn.clicked.connect(lambda: self._browse(self._tdx_path_edit))
        row1 = QHBoxLayout()
        row1.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        row1.addWidget(self._tdx_path_edit)
        row1.addWidget(browse_btn)
        conn_form.addRow(self._hint_label("TDX路径:"), row1)

        self._ds_combo = QComboBox()
        self._ds_combo.addItems(["Eltdx", "TDX"])
        self._ds_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_combo"]))
        conn_form.addRow(self._hint_label("数据引擎:"), self._ds_combo)
        self._conn_test_btn = QPushButton("测试数据源连接")
        self._conn_test_btn.setStyleSheet(self._dialog_btn_qss())
        self._conn_test_btn.setToolTip(
            "在后台检测各数据源连接（与主界面顶部「检测」同一套），结果见主界面状态灯与日志")
        self._conn_test_btn.clicked.connect(self._on_test_data_connection)
        self._conn_test_label = QLabel("")
        self._conn_test_label.setStyleSheet(
            f"color:{self._tokens_now()['text_muted']};"
            f"font-size:{fs(theme_tokens.FONT['sm'])}px;")
        conn_test_row = QHBoxLayout()
        conn_test_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        conn_test_row.addWidget(self._conn_test_btn)
        conn_test_row.addWidget(self._conn_test_label, 1)
        conn_form.addRow("", conn_test_row)
        self._conn_group.layout().addLayout(conn_form)
        t1.addWidget(self._conn_group)

        # --- 数据源 Key（同花顺概念追踪用）---
        # 【特殊备注：可回滚·概念追踪】纯新增分组：删掉本段 + _on_add/_on_del_datasource
        # + _load/_save_datasource_keys + _load/_on_accept 里的两行调用即可复原。
        # Key 只落在本机 data/settings.ini（与推送 token 同口径：不入库、不进发布包）。
        self._ds_key_group = self._new_group("数据源 Key")
        self._ds_key_table = QTableWidget(0, 2)
        self._ds_key_table.setHorizontalHeaderLabels(["名称", "Key"])
        self._ds_key_table.horizontalHeaderItem(0).setTextAlignment(Qt.AlignCenter)
        self._ds_key_table.setFixedHeight(scaled_size(120))
        self._ds_key_table.setColumnWidth(0, scaled_size(110))
        self._ds_key_table.horizontalHeader().setStretchLastSection(True)
        self._ds_key_table.verticalHeader().setVisible(False)
        self._ds_key_table.setSelectionBehavior(QTableWidget.SelectRows)
        self._ds_key_group.layout().addWidget(self._ds_key_table)
        self._ds_secret_del = _SecretDelegate(self._ds_key_table)
        self._ds_key_table.setItemDelegateForColumn(1, self._ds_secret_del)

        ds_btn_row = QHBoxLayout()
        ds_btn_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        ds_add = QPushButton("+ 添加")
        ds_add.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        ds_add.setStyleSheet(self._dialog_btn_qss())
        ds_add.clicked.connect(self._on_add_datasource)
        ds_btn_row.addWidget(ds_add)
        ds_del = QPushButton("- 删除选中")
        ds_del.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        ds_del.setStyleSheet(self._dialog_btn_qss())
        ds_del.clicked.connect(self._on_del_datasource)
        ds_btn_row.addWidget(ds_del)
        ds_get = QPushButton("怎么获取 Key？")
        ds_get.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        ds_get.setStyleSheet(self._dialog_btn_qss())
        ds_get.setToolTip("打开同花顺金融数据「API Key 管理」页面")
        ds_get.clicked.connect(self._on_open_fuyao_key_page)
        ds_btn_row.addWidget(ds_get)
        ds_test = QPushButton("测试 Key")
        ds_test.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        ds_test.setStyleSheet(self._dialog_btn_qss())
        ds_test.setToolTip("用表里第一行非空 Key 向同花顺发一个只读请求，验证 Key 是否可用")
        ds_test.clicked.connect(self._on_test_fuyao_key)
        ds_btn_row.addWidget(ds_test)
        ds_btn_row.addStretch()
        self._ds_key_group.layout().addLayout(ds_btn_row)
        self._ds_key_test_label = QLabel("")
        self._ds_key_test_label.setWordWrap(True)
        self._ds_key_test_label.setStyleSheet(
            f"color:{self._tokens_now()['text_muted']};"
            f"font-size:{fs(theme_tokens.FONT['sm'])}px;")
        self._ds_key_group.layout().addWidget(self._ds_key_test_label)

        ds_hint = QLabel(
            "同花顺（Fuyao）数据接口 Key：概念板块追踪用它取官方成分表、官方板块指数校核"
            "与历史回填；留空则只用本地口径（异机也能看，只是成分表不自动更新）。\n"
            "名称里带「同花顺」或「fuyao」的那一行才会被使用；Key 只保存在本机 "
            "data/settings.ini，不提交仓库、不进发布包，日志里只显示前 6 位。\n"
            "【怎么获取 Key】① 打开 https://fuyao.aicubes.cn/ 用同花顺账号登录；"
            "② 进入「API Key 管理」https://fuyao.aicubes.cn/admin/ ，点「创建 API Key」填个别名；"
            "③ 提交后弹窗里的完整 Key 只显示这一次，先复制（列表里也能再看）；"
            "④ 回到本页点「+ 添加」：名称填「同花顺Fuyao」，Key 粘贴 sk-fuyao-… 后点「确定」；"
            "⑤ 详细文档见 https://fuyao.aicubes.cn/docs/quickstart 。"
            "配好后总览 Top5 概念盘中每 2 分钟自动刷新。")
        ds_hint.setWordWrap(True)
        ds_hint.setVisible(False)
        try:
            self._ds_key_group.layout().insertWidget(0, self._hint_label("数据源 Key", ds_hint.text()))
        except Exception:
            pass
        ds_hint.setStyleSheet(
            f"color: {self._tokens_now()['text_muted']}; "
            f"font-size: {fs(theme_tokens.FONT['sm'])}px;")
        self._ds_key_group.layout().addWidget(ds_hint)
        t1.addWidget(self._ds_key_group)

        self._perf_group = self._new_group("性能模式")
        perf_form = self._form()
        self._perf_combo = QComboBox()
        self._perf_combo.addItems(["自动", "低", "中", "高"])
        self._perf_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_combo"]))
        self._perf_combo.setToolTip("自动按 CPU 档位选择；低/中/高对应不同下载并发上限")
        perf_form.addRow(self._hint_label("性能模式:"), self._perf_combo)
        self._perf_group.layout().addLayout(perf_form)
        t1.addWidget(self._perf_group)

        # --- 网络：HTTP 出口（推送 / 配图上传 / 休市日校准 / 一键更新共用同一条出口）---
        # 加这一组的原因：urllib 默认会读系统代理，Clash 退出后注册表里残留的
        # ProxyEnable=1 + 127.0.0.1:7890 会让上面四条链路同时「连接被拒」(WinError 10061)，
        # 表现为"明明有网却推送失败/更新失败"。详见 domain/net_egress.py 顶部说明。
        self._net_group = self._new_group("网络")
        net_form = self._form()
        self._net_mode_combo = QComboBox()
        for label, value in _NET_MODE_ITEMS:
            self._net_mode_combo.addItem(label, value)
        self._net_mode_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_combo"]))
        self._net_mode_combo.setToolTip(
            "自动：优先走这个域名上次成功的路线，其次直连；系统代理没进程监听时自动跳过。\n"
            "直连：完全不读系统代理（Clash 开着或没开都稳定）。\n"
            "跟随系统代理：与旧版本行为一致（可一键回退）。\n"
            "自定义代理：只用下面填写的地址。")
        self._net_mode_combo.currentIndexChanged.connect(self._on_net_mode_changed)
        net_form.addRow(self._hint_label("出口模式:"), self._net_mode_combo)

        self._net_proxy_edit = QLineEdit()
        self._net_proxy_edit.setPlaceholderText("http://127.0.0.1:7890")
        self._net_proxy_edit.setToolTip(
            "仅「自定义代理」使用；可带用户名密码，日志里会自动打码隐藏。")
        net_form.addRow(self._hint_label("代理地址:"), self._net_proxy_edit)

        self._net_status_label = QLabel("当前出口：未知")
        self._net_status_label.setWordWrap(True)
        self._net_status_label.setToolTip("按当前设置推断的顺序；实际路由会随网络环境自动调整")
        net_form.addRow("当前出口:", self._net_status_label)

        self._net_test_btn = QPushButton("测试网络")
        self._net_test_btn.setStyleSheet(self._dialog_btn_qss())
        self._net_test_btn.setToolTip(
            "对 pushplus / GitHub API / 图片服务域名各做一次只读连通性探测"
            "（不发送业务请求、不消耗推送额度），结果写入日志")
        self._net_test_btn.clicked.connect(self._test_network)
        net_test_row = QHBoxLayout()
        net_test_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        net_test_row.addWidget(self._net_test_btn)
        net_test_row.addStretch()
        net_form.addRow("", net_test_row)
        self._net_group.layout().addLayout(net_form)
        t1.addWidget(self._net_group)

        t1.addStretch()
        self._add_scroll_tab(tab1, "数据源")

        # --- Tab2: 选股范围 ---
        tab2 = QWidget()
        t2 = self._page_layout(tab2)
        self._board_group = self._new_group("板块范围")
        board_grid = QGridLayout()
        board_grid.setHorizontalSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        board_grid.setVerticalSpacing(scaled_size(theme_tokens.SPACE["xs"]))
        self._chk_sh  = QCheckBox("沪市 60")
        self._chk_sz  = QCheckBox("深市 00")
        self._chk_cy  = QCheckBox("创业 30")
        self._chk_kc  = QCheckBox("科创 68")
        self._chk_st  = QCheckBox("ST")
        self._chk_xst = QCheckBox("*ST")
        board_grid.addWidget(self._chk_sh,  0, 0)
        board_grid.addWidget(self._chk_sz,  0, 1)
        board_grid.addWidget(self._chk_cy,  0, 2)
        board_grid.addWidget(self._chk_kc,  1, 0)
        board_grid.addWidget(self._chk_st,  1, 1)
        board_grid.addWidget(self._chk_xst, 1, 2)
        self._board_group.layout().addLayout(board_grid)
        t2.addWidget(self._board_group)

        # --- 同一页：策略参数 ---
        self._param_group = self._new_group("策略参数")
        params_lay = QVBoxLayout()
        params_lay.setContentsMargins(0, 0, 0, 0)
        params_lay.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        self._param_group.layout().addLayout(params_lay)
        self._strategy_params_layout = params_lay  # 保存引用以便刷新
        t2.addWidget(self._param_group)
        t2.addStretch()
        self._add_scroll_tab(tab2, "选股与策略")

        # --- Tab3: 显示（字体与主题 + K线图表）---
        tab_kline = QWidget()
        t_kline = self._page_layout(tab_kline)
        self._look_group = self._new_group("字体与主题")
        ft = self._form()
        self._font_scale_spin = QSpinBox()
        self._font_scale_spin.setRange(80, 150)
        self._font_scale_spin.setValue(100)
        self._font_scale_spin.setSuffix("%")
        self._font_scale_spin.setSingleStep(5)
        self._font_scale_spin.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_num"]))
        ft.addRow(self._hint_label("字体缩放:"), self._font_scale_spin)
        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["浅色", "深色"])
        self._theme_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_narrow"]))
        ft.addRow(self._hint_label("主题颜色:"), self._theme_combo)
        self._look_group.layout().addLayout(ft)
        t_kline.addWidget(self._look_group)

        self._ma_group = self._new_group("均线")
        self._chk_ma = _SwitchCheckBox("显示均线 (MA)")
        self._chk_ma.setChecked(True)
        self._ma_group.layout().addWidget(self._chk_ma)

        ma_row = QHBoxLayout()
        ma_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        ma_row.addWidget(QLabel("均线周期:"))
        self._chk_ma5 = QCheckBox("MA5")
        self._chk_ma10 = QCheckBox("MA10")
        self._chk_ma20 = QCheckBox("MA20")
        self._chk_ma60 = QCheckBox("MA60")
        ma_row.addWidget(self._chk_ma5)
        ma_row.addWidget(self._chk_ma10)
        ma_row.addWidget(self._chk_ma20)
        ma_row.addWidget(self._chk_ma60)
        ma_row.addStretch()
        self._ma_group.layout().addLayout(ma_row)
        t_kline.addWidget(self._ma_group)

        self._kline_show_group = self._new_group("图表显示")
        adj_form = self._form()
        self._adj_combo = QComboBox()
        self._adj_combo.addItems(["前复权", "后复权", "不复权"])
        self._adj_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_narrow"]))
        adj_form.addRow(self._hint_label("复权模式:"), self._adj_combo)
        self._kline_show_group.layout().addLayout(adj_form)

        self._chk_mp = _SwitchCheckBox("显示中点连线 (MP)")
        self._chk_mp.setChecked(True)
        self._kline_show_group.layout().addWidget(self._chk_mp)

        # 显示根数：打开 K 线时显示最近多少根（数据最多载入 800 根）
        bars_form = self._form()
        self._kline_bars_combo = QComboBox()
        self._kline_bars_combo.addItems(["默认", "100", "200", "500", "全部"])
        self._kline_bars_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_narrow"]))
        self._kline_bars_combo.setToolTip(
            "打开 K 线时显示最近多少根日线（最多 800 根）；"
            "选「默认」则沿用上次缩放，也可随时手动拖动缩放")
        bars_form.addRow(self._hint_label("显示根数:"), self._kline_bars_combo)
        self._kline_show_group.layout().addLayout(bars_form)
        t_kline.addWidget(self._kline_show_group)
        t_kline.addStretch()
        self._add_scroll_tab(tab_kline, "显示")

        # --- Tab4: 推送 ---
        tab_push = QWidget()
        t_push = self._page_layout(tab_push)
        self._channel_group = self._new_group("推送渠道")
        self._token_table = QTableWidget(0, 2)
        self._token_table.setHorizontalHeaderLabels(["名称", "Token"])
        # 「名称」列（表头 + 内容）居中；Token 是长串，保持默认左对齐更好读
        self._token_table.horizontalHeaderItem(0).setTextAlignment(Qt.AlignCenter)
        self._token_table.setFixedHeight(scaled_size(120))
        self._token_table.setColumnWidth(0, scaled_size(100))
        self._token_table.horizontalHeader().setStretchLastSection(True)
        self._token_table.verticalHeader().setVisible(False)
        self._token_table.setSelectionBehavior(QTableWidget.SelectRows)
        self._channel_group.layout().addWidget(self._token_table)
        self._token_secret_del = _SecretDelegate(self._token_table)
        self._token_table.setItemDelegateForColumn(1, self._token_secret_del)

        token_btn_row = QHBoxLayout()
        token_btn_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        btn_add = QPushButton("+ 添加")
        btn_add.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        btn_add.setStyleSheet(self._dialog_btn_qss())
        btn_add.clicked.connect(self._on_add_token)
        token_btn_row.addWidget(btn_add)
        btn_del = QPushButton("- 删除选中")
        btn_del.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        btn_del.setStyleSheet(self._dialog_btn_qss())
        btn_del.clicked.connect(self._on_del_token)
        token_btn_row.addWidget(btn_del)
        btn_test_push = QPushButton("发送测试推送")
        btn_test_push.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        btn_test_push.setStyleSheet(self._dialog_btn_qss())
        btn_test_push.setToolTip("向表里所有非空 Token 各发一条测试消息（会消耗一次推送额度）")
        btn_test_push.clicked.connect(self._on_test_push)
        token_btn_row.addWidget(btn_test_push)
        token_btn_row.addStretch()
        self._channel_group.layout().addLayout(token_btn_row)
        self._push_test_label = QLabel("")
        self._push_test_label.setWordWrap(True)
        self._push_test_label.setStyleSheet(
            f"color:{self._tokens_now()['text_muted']};"
            f"font-size:{fs(theme_tokens.FONT['sm'])}px;")
        self._channel_group.layout().addWidget(self._push_test_label)
        t_push.addWidget(self._channel_group)

        self._push_img_group = self._new_group("K线图附件")
        self._chk_push_image = _SwitchCheckBox("推送附带近20日K线图（需 PushPlus 会员）")
        self._chk_push_image.setChecked(True)
        self._push_img_group.layout().addWidget(self._chk_push_image)

        img_row = QHBoxLayout()
        img_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        img_row.addWidget(QLabel("图片服务 secretKey"))
        self._push_secret_edit = QLineEdit()
        self._push_secret_edit.setEchoMode(QLineEdit.Password)
        self._push_secret_edit.setPlaceholderText("pushplus 开发者设置里的 secretKey")
        img_row.addWidget(self._push_secret_edit, 1)
        self._push_img_group.layout().addLayout(img_row)

        img_hint = QLabel(
            "K线图经 pushplus 官方图片服务上传：需会员，并在 pushplus 开发者设置里开启开放接口、"
            "配置 secretKey、把本机公网 IP 加入安全 IP 列表；图片 30 天后过期。")
        img_hint.setWordWrap(True)
        img_hint.setStyleSheet(
            f"color: {self._tokens_now()['text_muted']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        self._push_img_group.layout().addWidget(img_hint)
        t_push.addWidget(self._push_img_group)
        t_push.addStretch()
        self._add_scroll_tab(tab_push, "推送")

        # --- Tab5: 启动与更新 ---
        tab_update = QWidget()
        t_update = self._page_layout(tab_update)
        # 启动（从原「数据源与性能」页搬来）：开机自启动 + 自启动时的窗口方式（互斥）
        self._startup_group = self._new_group("启动")
        startup_form = self._form()
        self._autostart_check = _SwitchCheckBox("开机自启动")
        self._autostart_check.setToolTip(
            "登录 Windows 后自动打开本软件。写入当前用户的启动项，不需要管理员权限；"
            "取消勾选即移除该项。")
        startup_form.addRow(self._autostart_check)

        self._boot_min_check = QCheckBox("最小化启动")
        self._boot_max_check = QCheckBox("最大化窗口")
        self._boot_min_check.setToolTip("自启动时不显示主窗口，只驻留托盘；双击托盘图标可打开主界面")
        self._boot_max_check.setToolTip("自启动时正常显示主界面（与手动双击打开一致）")
        boot_row = QHBoxLayout()
        boot_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        boot_row.addWidget(self._boot_min_check)
        boot_row.addWidget(self._boot_max_check)
        boot_row.addStretch()
        # 互斥且必选其一：QButtonGroup 排他后，点已选中项不会取消（勾选框外观的单选行为）
        self._boot_group = QButtonGroup(self)
        self._boot_group.setExclusive(True)
        self._boot_group.addButton(self._boot_min_check)
        self._boot_group.addButton(self._boot_max_check)
        startup_form.addRow(self._hint_label("启动方式:"), boot_row)
        self._startup_group.layout().addLayout(startup_form)
        t_update.addWidget(self._startup_group)

        self._update_group = self._new_group("更新")
        update_form = self._form()
        self._update_current_lbl = QLabel(APP_VERSION)
        update_form.addRow("当前版本:", self._update_current_lbl)
        self._update_latest_lbl = QLabel("未检查")
        update_form.addRow("最新版本:", self._update_latest_lbl)
        self._update_token_edit = QLineEdit()
        self._update_token_edit.setPlaceholderText("GitHub 只读令牌；留空则只能用本地更新包")
        self._update_token_edit.setToolTip(
            "只读、仅授权发布仓的细粒度令牌，保存在 data/settings.ini，不要外传")
        self._update_token_edit.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_combo"]))
        self._update_token_edit.setEchoMode(QLineEdit.Password)
        update_form.addRow(self._hint_label("更新令牌:"), self._update_token_edit)
        self._update_group.layout().addLayout(update_form)
        t_update.addWidget(self._update_group)

        update_tip = QLabel(
            "「一键更新」会检查 GitHub 上的最新发布版并自动下载、校验，"
            "确认后由独立进程替换程序文件并重启；market_data、logs、设置与 venv 都会保留。\n"
            "无法联网时：把新版本 zip 原样放进程序目录的 updates 文件夹，"
            "再点「从本地更新包安装」。")
        update_tip.setWordWrap(True)
        update_tip.setStyleSheet(
            f"color: {self._tokens_now()['text_muted']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        t_update.addWidget(update_tip)

        update_row = QHBoxLayout()
        update_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        self._update_btn = QPushButton("一键更新")
        self._update_btn.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        self._update_btn.setStyleSheet(self._dialog_btn_qss(primary=True))
        self._update_btn.clicked.connect(
            lambda: self._mw._start_one_click_update(local=False))
        update_row.addWidget(self._update_btn)
        self._update_local_btn = QPushButton("从本地更新包安装")
        self._update_local_btn.setMinimumHeight(scaled_size(theme_tokens.SPACE["xxl"]))
        self._update_local_btn.setStyleSheet(self._dialog_btn_qss())
        self._update_local_btn.clicked.connect(
            lambda: self._mw._start_one_click_update(local=True))
        update_row.addWidget(self._update_local_btn)
        update_row.addStretch()
        t_update.addLayout(update_row)

        self._update_prog = QProgressBar()
        self._update_prog.setVisible(False)
        t_update.addWidget(self._update_prog)

        self._update_log = QTextEdit()
        self._update_log.setReadOnly(True)
        self._update_log.setMinimumHeight(scaled_size(120))
        self._update_log.setStyleSheet(
            f"font-family: Consolas; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        t_update.addWidget(self._update_log, 1)
        self._add_scroll_tab(tab_update, "启动与更新")

        # 构建时按旧 5 页搭的 13 个功能组 → 重排为 6 页 DSH 式清单
        self._rebuild_settings_pages()
        # --- 底部按钮 ---
        self._style_settings_groups()
        btn_row = QHBoxLayout()
        btn_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        self._reset_tab_btn = QPushButton("恢复本页默认")
        self._reset_tab_btn.setStyleSheet(self._dialog_btn_qss())
        self._reset_tab_btn.setToolTip("把当前这一页的选项改回默认值（密钥/Token 不动），点「保存」后生效")
        self._reset_tab_btn.clicked.connect(self._on_reset_defaults)
        btn_row.addWidget(self._reset_tab_btn)
        self._dirty_label = QLabel("")
        self._dirty_label.setStyleSheet(
            f"color:{self._tokens_now().get('warn', '#d29922')}; font-size:{fs(theme_tokens.FONT['base'])}px;")
        btn_row.addWidget(self._dirty_label)
        btn_row.addStretch()
        btn_ok = QPushButton("保存")
        self._save_btn = btn_ok
        btn_ok.setMinimumSize(scaled_size(theme_tokens.SIZE["btn_min_w"]), scaled_size(theme_tokens.SIZE["btn_h"]))
        btn_ok.setStyleSheet(self._dialog_btn_qss(primary=True))
        btn_ok.clicked.connect(self._on_accept)
        btn_row.addWidget(btn_ok)
        btn_cancel = QPushButton("取消")
        btn_cancel.setMinimumSize(scaled_size(theme_tokens.SIZE["btn_min_w"]), scaled_size(theme_tokens.SIZE["btn_h"]))
        btn_cancel.setStyleSheet(self._dialog_btn_qss())
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)
        main_lay.addLayout(btn_row)
        self._wire_dirty_tracking()

    def _save_update_settings(self):
        """保存更新令牌（其余更新项只有运行时语义，不需要持久化）。"""
        self._s.setValue("update/token", self._update_token_edit.text().strip())

    def append_update_log(self, text):
        """把更新进度写进设置页的日志框。"""
        self._update_log.append(str(text))

    def set_update_latest(self, version):
        self._update_latest_lbl.setText(str(version))

    def set_update_progress(self, done, total):
        self._update_prog.setVisible(True)
        self._update_prog.setMaximum(max(int(total or 0), 1))
        self._update_prog.setValue(int(done or 0))

    def set_update_running(self, running):
        """更新进行中禁用两个按钮（避免并发替换）。"""
        running = bool(running)
        self._update_btn.setEnabled(not running)
        self._update_local_btn.setEnabled(not running)
        self._update_prog.setVisible(running or self._update_prog.maximum() > 1)
        if running:
            self._update_prog.setMaximum(0)

    def _rebuild_settings_pages(self):
        """按新三栏结构建二级页面：左 4 分类 → 中间二级项 → 右侧各自独立的真实页面。"""
        # 刷新设置（新增）：仅影响计时器节拍，不改固定计算时点
        try:
            from ui.settings_schema import get_setting
            from ui.settings_schema import BY_KEY as _BY_KEY
            self._refresh_group = self._new_group("刷新设置")
            _rf = self._form()
            self._refresh_combos = {}
            for _key, _label in (
                ("refresh/index_minutes", "四大指数刷新间隔:"),
                ("refresh/concept_minutes", "Top5概念刷新间隔:"),
                ("refresh/emotion_minutes", "贪恐指数检查间隔:"),
                ("refresh/detect_minutes", "数据源状态灯检测间隔:"),
            ):
                _cb = QComboBox()
                _cb.addItems(_BY_KEY[_key].choices)
                _cb.setCurrentText(str(get_setting(self._s, _key)))
                _rf.addRow(self._hint_label(_label), _cb)
                self._refresh_combos[_key] = _cb
            self._refresh_group.layout().addLayout(_rf)
        except Exception:
            self._refresh_group = None
            self._refresh_combos = {}

        def _mk_scroll(title, desc, groups=None, extra=None):
            page = QWidget()
            lay = self._page_layout(page)
            ttl = QLabel(title)
            ttl.setStyleSheet(f"font-size:{fs(18)}px; font-weight:bold; color:{self._tokens_now()['text']};")
            lay.addWidget(ttl)
            dd = QLabel(desc)
            dd.setWordWrap(True)
            dd.setStyleSheet(f"color:{self._tokens_now()['text_muted']}; font-size:{fs(13)}px;")
            lay.addWidget(dd)
            _gl = [g for g in (groups or []) if g is not None]
            for _i, grp in enumerate(_gl):
                if _i:
                    _sep = QFrame()
                    _sep.setFrameShape(QFrame.HLine)
                    _sep.setFixedHeight(1)
                    _sep.setStyleSheet(f"background:{self._tokens_now()['border']}; border:none;")
                    lay.addWidget(_sep)
                lay.addWidget(grp)
            if extra is not None:
                extra(lay)
            lay.addStretch(1)
            sa = QScrollArea()
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.NoFrame)
            sa.setWidget(page)
            sa.setStyleSheet("QScrollArea { background: transparent; border: none; }")
            return sa

        common_subs = [
            ("启动与运行", "开机启动、启动方式与下载/维护的并发档位。", [self._startup_group, self._perf_group]),
            ("行情数据", "通达信日线数据目录、数据引擎与连接测试。", [self._conn_group]),
            ("数据接口", "同花顺 Fuyao 数据接口 Key 的管理。", [self._ds_key_group]),
            ("网络连接", "程序联网走哪条出口，及代理地址。", [self._net_group]),
            ("外观显示", "界面字体缩放与深浅色主题。", [self._look_group]),
            ("图表配置", "均线、复权方式与 K 线图显示选项。", [self._ma_group, self._kline_show_group]),
            ("刷新设置", "仅盘中生效；贪恐固定计算时点不受影响。", [self._refresh_group]),
        ]
        stock_subs = [
            ("板块范围", "扫描时纳入哪些板块。", [self._board_group]),
            ("策略参数", "各策略自己的参数。", [self._param_group]),
        ]

        def _upd_version(lay):
            f = self._form()
            f.addRow(self._hint_label("当前版本:"), self._update_current_lbl)
            f.addRow(self._hint_label("最新版本:"), self._update_latest_lbl)
            lay.addLayout(f)

        def _upd_online(lay):
            f = self._form()
            f.addRow(self._hint_label("更新令牌:"), self._update_token_edit)
            lay.addLayout(f)
            lay.addWidget(self._update_btn)

        def _upd_local(lay):
            tip = QLabel("把新版 zip 原样放进程序目录的 updates 文件夹，再点下面的按钮安装；"
                         "market_data、logs、设置与 venv 都会保留。")
            tip.setWordWrap(True)
            tip.setStyleSheet(f"color:{self._tokens_now()['text_muted']}; font-size:{fs(12)}px;")
            lay.addWidget(tip)
            lay.addWidget(self._update_local_btn)

        update_subs = [
            ("版本信息", "当前程序版本与已检查到的最新版本。", None, _upd_version),
            ("在线更新", "通过 GitHub 公开仓检查并一键更新（需更新令牌）。", None, _upd_online),
            ("本地更新", "离线安装已下载好的更新包。", None, _upd_local),
        ]

        cats = [("通用", common_subs), ("选股", stock_subs),
                ("通知", [("推送渠道", "PushPlus Token、图片密钥与推送测试。", [self._channel_group]),
                          ("推送内容", "推送里是否附带 K 线图附件。", [self._push_img_group])]),
                ("更新", update_subs)]
        self._sub_stacks = []
        self._sub_titles = []
        cat_pages = []
        for cat, subs in cats:
            cat_page = QWidget()
            cl = QVBoxLayout(cat_page)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(0)
            ss = QStackedWidget()
            titles = []
            for _sub in subs:
                if len(_sub) == 3:
                    title, desc, groups = _sub
                    extra = None
                else:
                    title, desc, groups, extra = _sub
                ss.addWidget(_mk_scroll(title, desc, groups, extra))
                titles.append(title)
            cl.addWidget(ss, 1)
            if cat == "更新":
                # 进度 + 日志放更新分类底部（三个更新子页共用，固定在底部操作栏之上）
                bottom = QWidget()
                bl = QVBoxLayout(bottom)
                bl.setContentsMargins(scaled_size(12), scaled_size(4), scaled_size(12), scaled_size(6))
                bl.addWidget(self._update_prog)
                bl.addWidget(self._update_log, 1)
                cl.addWidget(bottom)
            self._sub_stacks.append(ss)
            self._sub_titles.append(titles)
            cat_pages.append((cat_page, cat))

        # 旧 4 页不再使用：先清空 _stack（此时组/更新控件已迁到新页面）
        self._page_badges = {}
        while self._stack.count():
            _old = self._stack.widget(0)
            self._stack.removeWidget(_old)
            _old.deleteLater()
        self._nav_list.blockSignals(True)
        self._nav_list.clear()
        self._nav_list.blockSignals(False)
        self._stack.blockSignals(True)
        for cat_page, cat in cat_pages:
            self._stack.addWidget(cat_page)
            it = QListWidgetItem(cat)
            it.setSizeHint(QSize(0, scaled_size(40)))
            self._nav_list.addItem(it)
        self._stack.blockSignals(False)
        self._stack.setCurrentIndex(0)
        self._nav_list.blockSignals(True)
        self._nav_list.setCurrentRow(0)
        self._nav_list.blockSignals(False)
        self._fill_sub_nav(0)

    def _style_settings_groups(self):
        """所有字段集分组统一按 token 描色/定字号（与数据维护页同一档）。"""
        tp = self._tokens_now()
        for group in getattr(self, "_groups", []):
            if getattr(group, "_flat", False):
                from PyQt5.QtGui import QColor, QPainter, QPainter
                group.set_border_color(QColor(0, 0, 0, 0))
                group.set_background_color(None)
            else:
                group.set_border_color(tp["border"])
                group.set_background_color(tp["canvas"])
            group.set_title_color(tp["text"])
            group.set_title_font_size(fs(theme_tokens.FONT["title"]))
            group.set_content_font_size(fs(theme_tokens.FONT["base"]))

    def _restore_dialog_size(self):
        width = self._s.value("settings_dialog_width", 1050, type=int)
        height = self._s.value("settings_dialog_height", 720, type=int)
        if int(width or 0) < 980 or int(height or 0) < 620:
            width, height = 1050, 720     # 旧布局的小尺寸不再沿用
        self.resize(max(1, int(width)), max(1, int(height)))
        self.setMinimumSize(scaled_size(theme_tokens.SIZE["dialog_min_w"]), scaled_size(theme_tokens.SIZE["dialog_min_h"]))

    def _save_dialog_size(self):
        size = self.size()
        self._s.setValue("settings_dialog_width", max(1, size.width()))
        self._s.setValue("settings_dialog_height", max(1, size.height()))

    def _browse(self, edit):
        path = QFileDialog.getExistingDirectory(self, "选择TDX数据目录", edit.text() or "C:\\")
        if path:
            edit.setText(path)

    def _on_add_token(self):
        row = self._token_table.rowCount()
        self._token_table.insertRow(row)
        self._token_table.setItem(row, 0, self._token_name_item("新渠道"))
        self._token_table.setItem(row, 1, QTableWidgetItem(""))

    def _token_name_item(self, text):
        """推送渠道「名称」列单元格：内容居中（Token 列保持左对齐）。"""
        item = QTableWidgetItem(str(text))
        item.setTextAlignment(Qt.AlignCenter)
        return item

    def _on_del_token(self):
        row = self._token_table.currentRow()
        if row < 0:
            return
        item = self._token_table.item(row, 0)
        name = item.text() if item is not None else ""
        if QMessageBox.question(
                self, "删除推送渠道",
                "确定删除推送渠道「%s」？保存后立即生效，此操作不可撤销。" % name,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._token_table.removeRow(row)

    # ── 【特殊备注：可回滚·概念追踪】设置页「数据源 Key」表格（仿推送渠道写法）──
    def _on_open_fuyao_key_page(self):
        """打开同花顺金融数据「API Key 管理」页面（获取 Key 的入口）。"""
        from PyQt5.QtCore import QUrl
        from PyQt5.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl("https://fuyao.aicubes.cn/admin/"))

    # ── P0：搜索 / 密钥打码 / 未保存提示 / 恢复本页默认 ─────────────────────────
    def _on_show_secrets_toggled(self, on):
        """「显示密钥」开关：切换 Key/Token 列的遮罩与密文输入框。"""
        on = bool(on)
        for d in (getattr(self, "_ds_secret_del", None), getattr(self, "_token_secret_del", None)):
            if d is not None:
                d.set_reveal(on)
        for tbl in (getattr(self, "_ds_key_table", None), getattr(self, "_token_table", None)):
            if tbl is not None:
                tbl.viewport().update()
        mode = QLineEdit.Normal if on else QLineEdit.Password
        for ed in (getattr(self, "_update_token_edit", None), getattr(self, "_push_secret_edit", None)):
            if ed is not None:
                ed.setEchoMode(mode)

    def _tab_index_of_group(self, group):
        for i in range(self._tabs.count()):
            sa = self._tabs.widget(i)
            page = sa.widget() if hasattr(sa, "widget") else sa
            if page is not None and (page is group or page.isAncestorOf(group)):
                return i
        return -1

    def _group_search_text(self, group):
        parts = [str(getattr(group, "_title", ""))]
        for w in group.findChildren(QLabel):
            parts.append(w.text())
        for w in group.findChildren(QCheckBox):
            parts.append(w.text())
        for w in group.findChildren(QPushButton):
            parts.append(w.text())
        for w in group.findChildren(QComboBox):
            for i in range(w.count()):
                parts.append(w.itemText(i))
        return " ".join(p for p in parts if p).lower()

    def _on_settings_search(self, text):
        """顶部搜索：按各组标题+文字找匹配，跳到第一个命中并标记分组。"""
        q = str(text or "").strip().lower()
        hl = getattr(self, "_search_highlight", None)
        if hl is not None:
            try:
                hl.set_marker("", "")
            except Exception:
                pass
            self._search_highlight = None
        if not q:
            self._search_info.setVisible(False)
            return
        matches = [g for g in getattr(self, "_groups", ()) if q in self._group_search_text(g)]
        if not matches:
            self._search_info.setText("没有找到匹配的设置")
            self._search_info.setVisible(True)
            return
        chosen = matches[0]
        # 标签名也匹配 → 优先跳该页第一组
        for i in range(self._tabs.count()):
            if q in self._tabs.tabText(i).lower():
                for g in matches:
                    if self._tab_index_of_group(g) == i:
                        chosen = g
                        break
                break
        ti = self._tab_index_of_group(chosen)
        if ti >= 0:
            self._tabs.setCurrentIndex(ti)
            try:
                ss = self._sub_stacks[ti]
                for si in range(ss.count()):
                    _sa = ss.widget(si)
                    _pg = _sa.widget() if hasattr(_sa, "widget") else _sa
                    if _pg is not None and (_pg is chosen or _pg.isAncestorOf(chosen)):
                        self._sub_nav.setCurrentRow(si)
                        break
                _sa = ss.currentWidget()
                if _sa is not None and hasattr(_sa, "ensureWidgetVisible"):
                    _sa.ensureWidgetVisible(chosen, 0, 24)
            except Exception:
                pass
            try:
                chosen.set_marker("● ", self._tokens_now().get("primary", "#2ea043"))
                self._search_highlight = chosen
            except Exception:
                pass
        names = "、".join(str(getattr(g, "_title", "")) for g in matches[:5])
        self._search_info.setText(
            f"匹配 {len(matches)} 个分组：{names}" + (" …" if len(matches) > 5 else ""))
        self._search_info.setVisible(True)

    # ---- 未保存提示 ----
    def _wire_dirty_tracking(self):
        change = self._on_dirty_changed
        for w in (self._tdx_path_edit, self._net_proxy_edit, self._update_token_edit,
                  self._push_secret_edit):
            w.textChanged.connect(change)
        for c in (self._ds_combo, self._perf_combo, self._net_mode_combo,
                  self._adj_combo, self._kline_bars_combo, self._theme_combo):
            c.currentIndexChanged.connect(change)
        for w in (self._chk_sh, self._chk_sz, self._chk_cy, self._chk_kc, self._chk_st,
                  self._chk_xst, self._chk_ma, self._chk_ma5, self._chk_ma10, self._chk_ma20,
                  self._chk_ma60, self._chk_mp, self._chk_push_image,
                  self._autostart_check):
            w.toggled.connect(change)
        self._font_scale_spin.valueChanged.connect(change)
        self._token_table.itemChanged.connect(change)
        self._ds_key_table.itemChanged.connect(change)
        for _cb in getattr(self, "_refresh_combos", {}).values():
            _cb.currentIndexChanged.connect(change)

    def _on_dirty_changed(self, *_args):
        self._refresh_dirty_state()

    def _snapshot_state(self):
        def _cells(tbl):
            return tuple(
                tuple((tbl.item(r, c).text() if tbl.item(r, c) else "")
                      for c in range(tbl.columnCount()))
                for r in range(tbl.rowCount()))
        params = {}
        try:
            params = {k: w.text() for k, w in self._collect_param_widgets().items()}
        except Exception:
            pass
        return {
            "tdx": self._tdx_path_edit.text().strip(),
            "ds": self._ds_combo.currentText(),
            "perf": self._perf_combo.currentText(),
            "net_mode": self._net_mode_value(),
            "net_proxy": self._net_proxy_edit.text().strip(),
            "adj": self._adj_combo.currentText(),
            "boards": (self._chk_sh.isChecked(), self._chk_sz.isChecked(),
                       self._chk_cy.isChecked(), self._chk_kc.isChecked(),
                       self._chk_st.isChecked(), self._chk_xst.isChecked()),
            "ma": (self._chk_ma.isChecked(), self._chk_ma5.isChecked(),
                   self._chk_ma10.isChecked(), self._chk_ma20.isChecked(),
                   self._chk_ma60.isChecked()),
            "mp": self._chk_mp.isChecked(),
            "bars": self._kline_bars_combo.currentText(),
            "font": self._font_scale_spin.value(),
            "theme": self._theme_combo.currentText(),
            "token_table": _cells(self._token_table),
            "ds_key_table": _cells(self._ds_key_table),
            "push_image": self._chk_push_image.isChecked(),
            "push_secret": self._push_secret_edit.text(),
            "update_token": self._update_token_edit.text(),
            "autostart": self._autostart_check.isChecked(),
            "boot_min": self._boot_min_check.isChecked(),
            "params": tuple(sorted(params.items())),
            "refresh": tuple((k, w.currentText())
                              for k, w in getattr(self, "_refresh_combos", {}).items()),
        }

    def _after_load_dirty_state(self):
        self._dirty_tracking = True
        try:
            for w in self._collect_param_widgets().values():
                w.textChanged.connect(self._on_dirty_changed)
        except Exception:
            pass
        self._base_state = self._snapshot_state()
        self._refresh_dirty_state()

    def _refresh_dirty_state(self):
        if not getattr(self, "_dirty_tracking", False):
            return
        base = getattr(self, "_base_state", None)
        if base is None:
            return
        cur = self._snapshot_state()
        n = sum(1 for k, v in cur.items() if v != base.get(k))
        label = getattr(self, "_dirty_label", None)
        if label is not None:
            label.setText(f"有 {n} 项未保存" if n else "")
        try:
            self.setWindowTitle("设置 *" if n else "设置")
        except Exception:
            pass
        try:
            if getattr(self, "_save_btn", None) is not None:
                self._save_btn.setEnabled(bool(n))
        except Exception:
            pass

    def _on_reset_defaults(self):
        i = self._tabs.currentIndex()
        title = self._tabs.tabText(i)
        ans = QMessageBox.question(
            self, "恢复本页默认",
            f"把「{title}」这一页恢复为默认值？\n（Key / Token 不会清空；点「保存」后才生效）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        self._reset_tab_to_defaults(i)

    def _reset_tab_to_defaults(self, index):
        """把第 index 页的选项改回默认（Key/Token 不动），不落盘。"""
        if index == 0:      # 数据源
            self._ds_combo.setCurrentText("Eltdx")
            self._perf_combo.setCurrentText("自动")
            i = self._net_mode_combo.findData(net_egress.MODE_AUTO)
            if i >= 0:
                self._net_mode_combo.setCurrentIndex(i)
            self._net_proxy_edit.setText("")
        elif index == 1:    # 选股与策略
            for chk, default in ((self._chk_sh, True), (self._chk_sz, True),
                                 (self._chk_cy, True), (self._chk_kc, False),
                                 (self._chk_st, False), (self._chk_xst, False)):
                chk.setChecked(default)
            strat = getattr(self._mw, "_current_strategy", None)
            if strat is not None and getattr(strat, "params", None):
                for k, edit in self._collect_param_widgets().items():
                    info = strat.params.get(k)
                    if isinstance(info, dict) and "default" in info:
                        edit.setText(str(info.get("default")))
        elif index == 2:    # 显示
            self._font_scale_spin.setValue(100)
            self._theme_combo.setCurrentText("浅色")
            self._adj_combo.setCurrentText("前复权")
            self._chk_ma.setChecked(True)
            for chk in (self._chk_ma5, self._chk_ma10, self._chk_ma20, self._chk_ma60):
                chk.setChecked(True)
            self._chk_mp.setChecked(True)
            self._kline_bars_combo.setCurrentText("默认")
        elif index == 3:    # 推送
            self._chk_push_image.setChecked(True)
        elif index == 4:    # 启动与更新
            self._boot_max_check.setChecked(True)
        self._refresh_dirty_state()

    def _on_add_datasource(self):
        row = self._ds_key_table.rowCount()
        self._ds_key_table.insertRow(row)
        self._ds_key_table.setItem(row, 0, self._token_name_item("同花顺Fuyao"))
        self._ds_key_table.setItem(row, 1, QTableWidgetItem(""))

    def _on_del_datasource(self):
        row = self._ds_key_table.currentRow()
        if row < 0:
            return
        item = self._ds_key_table.item(row, 0)
        name = item.text() if item is not None else ""
        if QMessageBox.question(
                self, "删除数据源",
                "确定删除数据源「%s」？保存后立即生效，此操作不可撤销。" % name,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._ds_key_table.removeRow(row)

    def _load_datasource_keys(self):
        """读「数据源 Key」表；没有记录时给一行名称预置（Key 留空待填）。"""
        from engine.concept.config import FUYAO_KEY_SETTING

        self._ds_key_table.setRowCount(0)
        raw = self._s.value(FUYAO_KEY_SETTING, "")
        rows = []
        if raw:
            try:
                rows = json.loads(raw)
            except Exception:
                rows = []
        if not isinstance(rows, list) or not rows:
            rows = [{"name": "同花顺Fuyao", "key": ""}]
        for item in rows:
            if not isinstance(item, dict):
                continue
            row = self._ds_key_table.rowCount()
            self._ds_key_table.insertRow(row)
            self._ds_key_table.setItem(row, 0, self._token_name_item(item.get("name", "")))
            self._ds_key_table.setItem(row, 1, QTableWidgetItem(item.get("key", "")))

    def _save_datasource_keys(self):
        """保存「数据源 Key」表；空 Key 的行不落盘（与推送 token 同口径）。"""
        from engine.concept.config import FUYAO_KEY_SETTING

        rows = []
        for row in range(self._ds_key_table.rowCount()):
            name = self._ds_key_table.item(row, 0)
            key = self._ds_key_table.item(row, 1)
            n = name.text().strip() if name else ""
            k = key.text().strip() if key else ""
            if k:
                rows.append({"name": n or "同花顺Fuyao", "key": k})
        self._s.setValue(FUYAO_KEY_SETTING, json.dumps(rows, ensure_ascii=False))

    def _refresh_strategy_params(self):
        """Refresh strategy parameter widgets in Tab6."""
        lay = self._strategy_params_layout
        while lay.count():
            item = lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        strat = self._mw._current_strategy
        if strat and hasattr(strat, "params") and strat.params:
            for key, info in strat.params.items():
                row = QHBoxLayout()
                row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
                lbl = QLabel(str(info.get("label", key)))
                lbl.setMinimumWidth(scaled_size(96))
                val = info.get("value", info.get("default", 0))
                edit = QLineEdit(str(val))
                edit.setObjectName(f"param_{key}")
                edit.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_param"]))
                row.addWidget(lbl)
                row.addWidget(edit)
                row.addStretch()
                lay.addLayout(row)
        lay.addStretch()

    def _collect_param_widgets(self) -> dict:
        """收集策略参数面板中的 QLineEdit（objectName: param_<key>）。"""
        result = {}

        def walk(lay):
            for i in range(lay.count()):
                item = lay.itemAt(i)
                if item is None:
                    continue
                w = item.widget()
                if w is not None:
                    if isinstance(w, QLineEdit) and w.objectName().startswith("param_"):
                        result[w.objectName()[6:]] = w
                    continue
                sub = item.layout()
                if sub is not None:
                    walk(sub)

        walk(self._strategy_params_layout)
        return result

    def _load(self):
        # 新机器上 tdx_path 可能从未落盘（启动时只做了运行时兜底），这里用运行目录兜底，
        # 否则「数据目录」显示成空，一点确定就会把路径写空（名称表/K线全部失效）。
        self._tdx_path_edit.setText(
            self._s.value("tdx_path", "") or str(getattr(self._mw, "_tdx_path", "") or ""))
        self._update_token_edit.setText(self._s.value("update/token", ""))
        # 开机自启动：以注册表真实状态为准（用户可能手动删过启动项），不依赖 INI 里的缓存值
        autostart_ok = autostart.is_supported()
        boot_min = bool(get_setting(self._s, "startup/minimized"))
        self._autostart_check.setChecked(autostart.is_enabled() if autostart_ok else False)
        self._autostart_check.setEnabled(autostart_ok)
        if not autostart_ok:
            self._autostart_check.setToolTip("仅 Windows 支持开机自启动")
        elif self._autostart_check.isChecked():
            self._autostart_check.setToolTip(
                "已开启。当前启动项：\n" + autostart.command_for(ROOT_DIR, boot_min))
        self._boot_min_check.setChecked(boot_min)
        self._boot_max_check.setChecked(not boot_min)
        ds = get_setting(self._s, "data_source")
        if ds in ("MiniQmt", "PyTdx", "Mootdx"):
            ds = "Eltdx"
            self._s.setValue("data_source", ds)
        idx = self._ds_combo.findText(ds)
        if idx >= 0: self._ds_combo.setCurrentIndex(idx)
        elif ds not in ("Eltdx", "TDX"):
            self._ds_combo.setCurrentIndex(0)

        perf = get_setting(self._s, "perf_mode")
        pidx = self._perf_combo.findText(perf)
        if pidx >= 0: self._perf_combo.setCurrentIndex(pidx)

        # 网络出口：模式 + 自定义代理地址（键名与 main.py 共用 engine.app_settings）
        net_mode = str(self._s.value(NET_MODE_KEY, net_egress.MODE_AUTO)
                       or net_egress.MODE_AUTO)
        nidx = self._net_mode_combo.findData(net_mode)
        self._net_mode_combo.setCurrentIndex(nidx if nidx >= 0 else 0)
        self._net_proxy_edit.setText(str(self._s.value(NET_PROXY_KEY, "") or ""))
        self._on_net_mode_changed()
        self._refresh_net_status()

        adj = get_setting(self._s, "adj_mode")
        idx = self._adj_combo.findText(adj)
        if idx >= 0: self._adj_combo.setCurrentIndex(idx)

        self._chk_sh.setChecked(get_setting(self._s, "inc_sh"))
        self._chk_sz.setChecked(get_setting(self._s, "inc_sz"))
        self._chk_cy.setChecked(get_setting(self._s, "inc_cy"))
        self._chk_kc.setChecked(get_setting(self._s, "inc_kc"))
        self._chk_st.setChecked(get_setting(self._s, "inc_st"))
        self._chk_xst.setChecked(get_setting(self._s, "inc_xst"))

        self._chk_ma.setChecked(get_setting(self._s, "ma_enabled"))
        ma_str = get_setting(self._s, "ma_periods") or "5,10,20,60"
        try:
            ma_values = {int(x.strip()) for x in ma_str.split(",") if x.strip()}
        except Exception:
            ma_values = set()
        if not (ma_values & {5, 10, 20, 60}):
            ma_values = {5, 10, 20, 60}
        self._chk_ma5.setChecked(5 in ma_values)
        self._chk_ma10.setChecked(10 in ma_values)
        self._chk_ma20.setChecked(20 in ma_values)
        self._chk_ma60.setChecked(60 in ma_values)
        self._chk_mp.setChecked(get_setting(self._s, "mp_enabled"))
        bars = str(get_setting(self._s, "kline_view_bars") or "").strip()
        bi = self._kline_bars_combo.findText(bars)
        self._kline_bars_combo.setCurrentIndex(bi if bi >= 0 else 0)

        self._token_table.setRowCount(0)
        self._refresh_strategy_params()
        raw = self._s.value("pushplus_tokens", "")
        tokens = []
        if raw:
            try: tokens = json.loads(raw)
            except Exception: pass
        else:
            old = self._s.value("pushplus_token", "")
            if old: tokens = [{"name": "默认", "token": old}]
        if not tokens:
            tokens = [{"name": "", "token": ""}]
        for t in tokens:
            row = self._token_table.rowCount()
            self._token_table.insertRow(row)
            self._token_table.setItem(row, 0, self._token_name_item(t.get("name", "")))
            self._token_table.setItem(row, 1, QTableWidgetItem(t.get("token", "")))

        self._load_datasource_keys()   # 【特殊备注：可回滚·概念追踪】

        fs = get_setting(self._s, "font_scale")
        self._font_scale_spin.setValue(fs)

        self._chk_push_image.setChecked(get_setting(self._s, "push_image_enabled"))
        self._push_secret_edit.setText(self._s.value("pushplus_image_secret", "") or "")

        theme = get_setting(self._s, "theme")
        ti = self._theme_combo.findText(theme)
        if ti >= 0: self._theme_combo.setCurrentIndex(ti)


    def _on_accept(self):
        _backup = None
        _ext = None
        try:
            _backup = {k: self._s.value(k) for k in self._s.allKeys()}
            # 外部副作用大多无法随 ini 回滚：保存前记录网络/自启动/数据目录旧状态，
            # 失败时尽量一并复原（目的：避免出现“设置已回滚但网络出口/自启已经变了”）
            _ext = {
                "autostart": bool(autostart.is_enabled()) if autostart.is_supported() else False,
                "boot_min": bool(get_setting(self._s, "startup/minimized")),
                "tdx_path": str(getattr(self._mw, "_tdx_path", "") or ""),
            }
        except Exception:
            _backup = _backup if _backup is not None else None
        try:
            self._on_accept_impl()
        except Exception as exc:
            if _backup is not None:
                try:
                    self._s.clear()
                    for _k, _v in _backup.items():
                        self._s.setValue(_k, _v)
                    self._s.sync()
                except Exception:
                    pass
            if _ext is not None:
                # 已 apply 的副作用按旧值再 apply 回去（best-effort）
                try:
                    apply_network_config(settings=self._s)
                except Exception:
                    pass
                try:
                    if autostart.is_supported():
                        autostart.sync(ROOT_DIR, bool(_ext.get("autostart")),
                                       minimized=bool(_ext.get("boot_min")))
                except Exception:
                    pass
                try:
                    if _ext.get("tdx_path") and getattr(self._mw, "_tdx_path", "") != _ext["tdx_path"]:
                        self._mw._tdx_path = _ext["tdx_path"]
                        self._mw._init_provider(_ext["tdx_path"])
                except Exception:
                    pass
            try:
                QMessageBox.warning(self, "保存失败", f"设置没有保存成功：{exc}\n已恢复原设置，已填写的内容仍然保留，请修正后重试。")
            except Exception:
                pass

    def reject(self):
        try:
            if self.isVisible() and getattr(self, "_dirty_tracking", False):
                cur = self._snapshot_state()
                if cur != getattr(self, "_base_state", cur):
                    ans = QMessageBox.question(
                        self, "未保存的修改", "有未保存的修改，放弃并关闭？",
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                    if ans != QMessageBox.Yes:
                        return
        except Exception:
            pass
        super().reject()

    def _on_accept_impl(self):
        s = self._s
        # 空数据目录会直接废掉本地数据（名称表为空、K线取不到）：沿用当前目录而不是写空
        typed_path = self._tdx_path_edit.text().strip()
        new_path = typed_path or str(getattr(self._mw, "_tdx_path", "") or "")
        if new_path != typed_path:
            self._tdx_path_edit.setText(new_path)
            if new_path:
                self._mw._log(f"[设置] 数据目录不能为空，已沿用当前目录: {new_path}")
        s.setValue("tdx_path", new_path)
        s.setValue("data_source", self._ds_combo.currentText())
        s.setValue("perf_mode", self._perf_combo.currentText())
        s.setValue("adj_mode", self._adj_combo.currentText())
        s.setValue("inc_sh",  self._chk_sh.isChecked())
        s.setValue("inc_sz",  self._chk_sz.isChecked())
        s.setValue("inc_cy",  self._chk_cy.isChecked())
        s.setValue("inc_kc",  self._chk_kc.isChecked())
        s.setValue("inc_st",  self._chk_st.isChecked())
        s.setValue("inc_xst", self._chk_xst.isChecked())
        s.setValue("ma_enabled", self._chk_ma.isChecked())
        ma_parts = []
        for period, chk in ((5, self._chk_ma5), (10, self._chk_ma10),
                            (20, self._chk_ma20), (60, self._chk_ma60)):
            if chk.isChecked():
                ma_parts.append(str(period))
        s.setValue("ma_periods", ",".join(ma_parts) or "5,10,20,60")
        s.setValue("mp_enabled", self._chk_mp.isChecked())
        bars = self._kline_bars_combo.currentText()
        s.setValue("kline_view_bars", "" if bars == "默认" else bars)
        s.setValue("font_scale", self._font_scale_spin.value())
        s.setValue("theme", self._theme_combo.currentText())
        self._save_update_settings()
        try:
            for _k, _cb in getattr(self, "_refresh_combos", {}).items():
                self._s.setValue(_k, _cb.currentText())
            self._mw._apply_refresh_intervals()
        except Exception:
            pass

        # 网络出口：写盘后立刻生效——下一次推送/更新/日历校准就走新出口，不必重启程序
        s.setValue(NET_MODE_KEY, self._net_mode_value())
        s.setValue(NET_PROXY_KEY, self._net_proxy_edit.text().strip())
        try:
            apply_network_config(settings=self._s)   # 与界面同源，避免另开一份设置
            self._mw._log("[网络] 出口已更新: " + net_egress.status_text())
            self._refresh_net_status()
        except Exception as exc:
            self._mw._log("[网络] 出口更新失败: %s" % exc)

        # 开机自启动：注册表是唯一真值来源。开启时总是按「当前程序目录」重写命令，
        # 所以换目录/换机、或改了「启动方式」之后再保存一次设置即可自愈。
        boot_min = bool(self._boot_min_check.isChecked())
        s.setValue("startup/minimized", boot_min)
        if autostart.is_supported():
            was_on = autostart.is_enabled()
            want_on = bool(self._autostart_check.isChecked())
            ok, detail = autostart.sync(ROOT_DIR, want_on, minimized=boot_min)
            if not ok:
                # 失败（缺 venv / 无权限）时把勾选回退到真实状态，避免界面与实际不符
                self._autostart_check.setChecked(autostart.is_enabled())
                self._mw._log(f"[设置] 开机自启动未生效: {detail}")
                QMessageBox.warning(self, "开机自启动", f"设置开机自启动失败：{detail}")
            elif want_on != was_on:
                self._mw._log("[设置] 开机自启动已" + ("开启" if want_on else "关闭"))

        tokens = []
        for row in range(self._token_table.rowCount()):
            name = self._token_table.item(row, 0)
            token = self._token_table.item(row, 1)
            n = name.text().strip() if name else ""
            tok = token.text().strip() if token else ""
            if tok:
                tokens.append({"name": n or f"渠道{row+1}", "token": tok})
        s.setValue("pushplus_tokens", json.dumps(tokens, ensure_ascii=False))
        self._save_datasource_keys()   # 【特殊备注：可回滚·概念追踪】
        s.setValue("push_image_enabled", self._chk_push_image.isChecked())
        s.setValue("pushplus_image_secret", self._push_secret_edit.text().strip())

        # 写回策略参数（参数面板 -> 当前策略，并持久化到设置）
        strat = self._mw._current_strategy
        if strat is not None and getattr(strat, "params", None):
            for key, edit in self._collect_param_widgets().items():
                info = strat.params.get(key)
                if not isinstance(info, dict) or "value" not in info:
                    continue
                try:
                    if isinstance(info["value"], float):
                        val = float(edit.text().strip())
                    else:
                        val = int(edit.text().strip())
                except ValueError:
                    continue
                if "min" in info:
                    val = max(val, info["min"])
                if "max" in info:
                    val = min(val, info["max"])
                info["value"] = val
            s.setValue("strategy_params/" + strat.name,
                       json.dumps({k: v.get("value") for k, v in strat.params.items()},
                                  ensure_ascii=False))
            self._mw._log(f"策略参数已更新: {strat.name}")

        self._mw._tdx_path = new_path
        self._mw._init_provider(self._mw._tdx_path)
        self._mw.scanner = Scanner(self._mw.provider, adj_mode=self._mw._scanner_adj_mode())
        self._mw.fg_engine = FearGreedEngine(self._mw.provider, tdx_path=self._mw._tdx_path)
        self._mw._rebind_fg_engine()
        # 重建 scheduler 并重启
        self._mw._init_scheduler()
        if self._mw.scheduler.is_running:
            self._mw.scheduler.restart()
        msg = "设置已保存: " + self._ds_combo.currentText()
        self._mw._log(msg)
        # 同步选股范围到定时调度器
        self._mw._sync_scheduler_filters()
        if self._mw.scheduler and self._mw.scheduler.is_running:
            self._mw.scheduler.restart()
        # 应用主题
        self._mw._apply_theme()
        self._apply_kline_view_bars()
        # 已保存反馈：主窗口状态栏 toast + 弹窗底部标记
        try:
            if getattr(self._mw, "_status", None) is not None:
                self._mw._status.showMessage("✓ 设置已保存", 4000)
        except Exception:
            pass
        try:
            self._dirty_tracking = False
            self._dirty_label.setText("✓ 已保存")
        except Exception:
            pass
        self.accept()

    def _apply_kline_view_bars(self):
        """「显示根数」保存后立即应用到当前 K 线（不重新拉数据）。"""
        w = getattr(self._mw, "_kline", None)
        if w is None or getattr(w, "_df", None) is None:
            return
        try:
            w._restore_view_range()
        except Exception:
            pass

    # ── 「网络」分组：出口模式 / 自定义代理 / 诊断 ─────────────────────────

    def _net_mode_value(self) -> str:
        """下拉框当前项对应的出口模式值（存在 userData 里）。"""
        data = self._net_mode_combo.currentData()
        return str(data or net_egress.MODE_AUTO)

    def _on_net_mode_changed(self, _index=0):
        """只有「自定义代理」需要填地址：其余模式把输入框置灰（内容保留不丢）。"""
        manual = self._net_mode_value() == net_egress.MODE_MANUAL
        self._net_proxy_edit.setEnabled(manual)

    def _refresh_net_status(self):
        """状态行显示"当前会按什么顺序选路"（读取失败也不让界面报错）。"""
        try:
            self._net_status_label.setText(net_egress.status_text())
        except Exception:
            self._net_status_label.setText("当前出口：未知")

    def _test_network(self):
        """「测试网络」：对只读端点做连通性探测，结果写日志并刷新状态行。

        探测走后台线程（三条路各 1.5s 上限，避免卡住设置窗口），且只做 GET +
        读响应头即断开，不发送任何业务请求、不消耗推送额度。新增探测目标时
        必须是"无副作用的只读端点"（见 domain/net_egress.probe 的约束）。
        """
        if getattr(self, "_net_probe_worker", None) is not None:
            return
        targets = [
            ("pushplus", "https://www.pushplus.plus/"),
            ("GitHub API", "https://api.github.com/"),
            ("图片服务", "https://pic.pushplus.plus/"),
        ]

        class _NetProbeWorker(SafeWorker):
            """后台探测线程：跑完发一次结果（异常由 SafeWorker 兜底）。"""
            sig_done = pyqtSignal(object)

            def _run(self):
                self.sig_done.emit(net_egress.probe(targets))

        self._net_test_btn.setEnabled(False)
        self._mw._log("[网络] 开始连通性诊断（只读探测，不发送任何业务请求）...")
        worker = _NetProbeWorker(self)
        worker.sig_done.connect(self._on_net_probe_done)
        worker.sig_error.connect(lambda msg: self._mw._log("[网络] 诊断失败: %s" % msg))
        worker.finished.connect(self._on_net_probe_finished)
        self._net_probe_worker = worker
        worker.start()

    def _on_net_probe_done(self, result):
        """诊断结果：写日志 + 在分组里显示同一行摘要。

        例：直连 120ms ✅ / 系统代理 10061 ❌ → 当前使用：直连
        （4xx/5xx 会算"网络可达"，见 domain/net_egress.probe 的说明。）
        """
        try:
            text = net_egress.apply_probe_result(result)
        except Exception as exc:
            text = "诊断结果解析失败: %s" % exc
        self._mw._log("[网络] 诊断结果: " + text)
        try:
            self._net_status_label.setText("最近诊断：" + text)
        except Exception:
            pass

    def _on_net_probe_finished(self):
        """探测线程结束：恢复按钮，允许再次测试。"""
        self._net_probe_worker = None
        try:
            self._net_test_btn.setEnabled(True)
        except Exception:
            pass

    # ── P0：三个「测试」按钮 ────────────────────────────────────────────────
    def _on_test_data_connection(self):
        """测试数据源连接：复用主窗口顶部「检测」那套（后台线程，结果见状态灯/日志）。"""
        fn = getattr(self._mw, "_request_source_detect", None)
        if not callable(fn):
            self._conn_test_label.setText("当前环境不支持连接检测")
            return
        try:
            started = fn(reason="设置-测试连接", force=True)
        except Exception as e:
            self._conn_test_label.setText(f"检测失败：{e}")
            return
        self._conn_test_label.setText(
            "已发起检测，结果见主界面状态灯与日志" if started else "检测已在运行中")

    def _on_test_fuyao_key(self):
        """测试表里第一行非空 Key。"""
        key = ""
        for row in range(self._ds_key_table.rowCount()):
            it = self._ds_key_table.item(row, 1)
            if it is not None and it.text().strip():
                key = it.text().strip()
                break
        if not key:
            self._ds_key_test_label.setText(
                "请先填写同花顺 Key（没有 Key 可点「怎么获取 Key？」）")
            return
        w = getattr(self, "_key_test_worker", None)
        if w is not None and w.isRunning():
            return
        self._ds_key_test_label.setText("正在测试 Key…")
        w = _FuyaoKeyTestWorker(key, self)
        w.sig_done.connect(self._on_fuyao_key_tested)
        w.sig_error.connect(lambda m: self._ds_key_test_label.setText("测试失败：" + str(m)))
        w.finished.connect(lambda: setattr(self, "_key_test_worker", None))
        self._key_test_worker = w
        w.start()

    def _on_fuyao_key_tested(self, res):
        res = res if isinstance(res, dict) else {}
        if res.get("ok"):
            self._ds_key_test_label.setText(
                "✓ Key 可用（" + str(res.get("detail") or "") + "）")
        else:
            self._ds_key_test_label.setText(
                "✗ Key 不可用：" + str(res.get("detail") or ""))
        try:
            self._mw._log("[设置] 同花顺 Key 测试: " +
                          ("可用" if res.get("ok") else "不可用"))
        except Exception:
            pass

    def _on_test_push(self):
        """给表里所有非空 Token 发一条测试消息。"""
        tokens = []
        for row in range(self._token_table.rowCount()):
            it = self._token_table.item(row, 1)
            if it is not None and it.text().strip():
                tokens.append(it.text().strip())
        if not tokens:
            self._push_test_label.setText("请先填写推送 Token（+ 添加）")
            return
        w = getattr(self, "_push_test_worker", None)
        if w is not None and w.isRunning():
            return
        self._push_test_label.setText(f"正在发送测试推送（{len(tokens)} 个渠道）…")
        w = _PushTestWorker(tokens, self)
        w.sig_done.connect(self._on_push_tested)
        w.sig_error.connect(lambda m: self._push_test_label.setText("测试失败：" + str(m)))
        w.finished.connect(lambda: setattr(self, "_push_test_worker", None))
        self._push_test_worker = w
        w.start()

    def _on_push_tested(self, res):
        res = res if isinstance(res, dict) else {}
        ok = int(res.get("ok") or 0)
        total = int(res.get("total") or 0)
        self._push_test_label.setText(f"测试推送已发送：成功 {ok}/{total} 个渠道")
        try:
            self._mw._log("[设置] 测试推送: 成功 %d/%d" % (ok, total))
        except Exception:
            pass
