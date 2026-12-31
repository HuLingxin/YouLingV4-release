# -*- coding: utf-8 -*-
"""市场总览（左栏唯一内容区，扁平原生风格，可滚动）。

结构：贪恐量表 + 三大指数 + 涨跌停比例条 + Top5 概念，纵向铺满。
交互：点击「贪恐」量表/标题钮 → 原位展开折线图（其余分区下移，整体可滚动）；
点击「涨跌停」比例条/标题钮 → 原位展开柱状图；再点收起还原成量表/比例条。
图表复用 EmotionPanel 作数据/渲染/持久化引擎（折线、柱状各自保存缩放区间），
把引擎的 score/limit 图与精简控制行（回看范围/曲线）嵌进对应分区。

只读本地数据，不联网。红绿配色走 ui.theme._tokens（红涨= danger，绿跌= success）。
"""
from PyQt5.QtCore import QSize, Qt, QRectF, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QLinearGradient, QPainter
from PyQt5.QtWidgets import (QComboBox, QFrame, QGridLayout, QHBoxLayout,
                             QLabel, QLayout, QPushButton, QScrollArea,
                             QSizePolicy, QVBoxLayout, QWidget)

from ui.theme import _tokens as theme_tokens
from ui.utils import fs, scaled_size

_PCT_COLOR = {"up": "danger", "down": "success", "flat": "text_muted"}
_INDEX_NAMES = ("上证指数", "深证成指", "创业板指", "沪深300")
_CONCEPT_TOP = 5
_CHART_H = 230          # 内联图表高度基准（随字号缩放）
_RANGE_ITEMS = ("1月", "3月", "6月", "全部")


class _ShrinkLabel(QLabel):
    """最小宽度为 0 的标签：正常按 sizeHint 显示，空间不足时可被压窄。

    普通 QLabel 的 minimumSizeHint 就是文字宽度，左栏一窄就把整块内容顶宽、
    右侧的「›」与数字被分割条压住；只设 setMinimumWidth(0) 不够（布局仍取
    minimumSizeHint），必须连 minimumSizeHint 一起放宽。
    """

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())


class _ClickLabel(_ShrinkLabel):
    """可点的标签（Top5 概念行：点一下展开成分股）。"""

    clicked = pyqtSignal()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)


class _ConceptMemberRow(QWidget):
    """成分股一行：左键 → 右侧看 K 线；右键 → 加入/删除自选。"""

    clicked = pyqtSignal()
    menu_requested = pyqtSignal(object)      # 右键的全局坐标 QPoint

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)

    def contextMenuEvent(self, e):
        self.menu_requested.emit(e.globalPos())
        e.accept()


def format_pct(v) -> tuple:
    if v is None:
        return ("—", "flat")
    v = float(v)
    return (f"{v:+.2f}%", "up" if v > 0 else ("down" if v < 0 else "flat"))


def format_limit(up, down, seal_rate) -> dict:
    has_limit = (up or 0) > 0 or (down or 0) > 0
    nums = f"{int(up or 0)}/{int(down or 0)}" if has_limit else "—"
    seal = f"{seal_rate:.0f}%" if seal_rate is not None else "—"
    return {"nums": nums, "seal": seal}


class _Gauge(QWidget):
    """贪恐 0–100 量表（可点击展开折线图）。"""
    clicked = pyqtSignal()

    def __init__(self, pal, parent=None):
        super().__init__(parent)
        self._pal = pal
        self._score = None
        # 高度按「细条 + 下方 0/100 文字」算足，否则文字会被裁掉一半
        self.setFixedHeight(2 + max(4, fs(6)) + 2 + fs(15))
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("点击展开贪恐走势（折线图）")

    def set_score(self, score):
        self._score = score
        self.update()

    def set_palette(self, pal):
        self._pal = pal
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        y, bh = 2, max(4, fs(6))
        g = QLinearGradient(0, 0, w, 0)
        g.setColorAt(0.0, QColor(self._pal["success"]))
        g.setColorAt(0.5, QColor(self._pal["warn"]))
        g.setColorAt(1.0, QColor(self._pal["danger"]))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawRoundedRect(QRectF(0, y, w, bh), bh / 2, bh / 2)
        if self._score is not None:
            x = w * max(0.0, min(100.0, float(self._score))) / 100.0
            p.setBrush(QColor(self._pal["text"]))
            p.drawRoundedRect(QRectF(x - 1.5, y - 2, 3, bh + 4), 1.5, 1.5)
        p.setPen(QColor(self._pal["text_muted"]))
        p.setFont(QFont("Microsoft YaHei", max(7, fs(8))))
        ty = y + bh + 2
        # 文字框给足高度，两端各留 1px，避免「0 / 100」被裁或贴边
        p.drawText(QRectF(1, ty, w - 2, fs(15)), Qt.AlignLeft | Qt.AlignTop, "0")
        p.drawText(QRectF(1, ty, w - 2, fs(15)), Qt.AlignRight | Qt.AlignTop, "100")
        p.end()


class _RatioBar(QWidget):
    """涨跌停红绿比例条（可点击展开柱状图）。"""
    clicked = pyqtSignal()

    def __init__(self, pal, parent=None):
        super().__init__(parent)
        self._pal = pal
        self._up = 0
        self._down = 0
        self.setFixedHeight(max(6, fs(8)))
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("点击展开涨跌停走势（柱状图）")

    def set_counts(self, up, down):
        self._up = int(up or 0)
        self._down = int(down or 0)
        self.update()

    def set_palette(self, pal):
        self._pal = pal
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)

    def paintEvent(self, _e):
        total = self._up + self._down
        if total <= 0:
            return
        p = QPainter(self)
        w = self.width()
        r = self._up / total
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self._pal["danger"]))
        p.drawRect(QRectF(0, 0, w * r, self.height()))
        p.setBrush(QColor(self._pal["success"]))
        p.drawRect(QRectF(w * r, 0, w * (1 - r), self.height()))
        p.end()


class OverviewCard(QWidget):
    """左栏总览：扁平分区 + 贪恐/涨跌停原位可展开图表（复用 EmotionPanel 引擎）。"""

    conceptRefreshRequested = pyqtSignal()   # 点了 Top5 概念右边的「刷新」
    conceptClicked = pyqtSignal(str)         # 点了 Top5 某概念（请求展开成分股）
    conceptStockClicked = pyqtSignal(str, str)          # 点成分股 (code, name) → 右侧看 K 线
    conceptStockMenuRequested = pyqtSignal(str, str, object)   # 右键成分股 (code, name, pos) → 自选菜单

    def __init__(self, parent=None, is_dark=True, data_dir="", provider=None,
                 v1_loader=None, log_cb=None, settings=None):
        super().__init__(parent)
        self._is_dark = is_dark
        self._data_dir = data_dir
        self._provider = provider
        self._v1_loader = v1_loader
        self._log_cb = log_cb
        self._settings = settings
        self._last_data = {}
        self._score_expanded = False
        self._limit_expanded = False
        self._engine = None
        self._header_labels = []      # [(QLabel, 文本)]：换肤时按新主题重画
        self._build_ui()

    # ── 构建 ────────────────────────────────────────────────────────────
    def _pal(self):
        return theme_tokens.palette(self._is_dark)

    def _header(self, text):
        """分区标题：橙色竖条 + 高亮文字，比正文明显，扫一眼就能定位各块。"""
        lbl = _ShrinkLabel("")
        lbl.setTextFormat(Qt.RichText)
        self._make_shrinkable(lbl)
        self._header_labels.append((lbl, text))
        self._paint_header(lbl, text)
        return lbl

    @staticmethod
    def _make_shrinkable(lbl):
        """允许被压窄到 0：左栏拖很窄时，标题文字先让位，右侧「›」展开箭头才不会跑出去。"""
        lbl.setMinimumWidth(0)
        # 注意必须是 Preferred 而不是 Ignored：Ignored 会把 sizeHint 也丢掉，
        # 配合后面的 addStretch(1) 会让标签拿到 0 宽度（标题直接消失）。
        lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)

    def _paint_header(self, lbl, text):
        pal = self._pal()
        lbl.setText(f'<span style="color:{pal["warn"]}">▍</span>'
                    f'<span style="color:{pal["text"]}">&nbsp;{text}</span>')
        lbl.setStyleSheet(f"font-size:{fs(14)}px;font-weight:bold;")

    def _divider(self):
        d = QFrame()
        d.setFrameShape(QFrame.HLine)
        d.setFixedHeight(1)
        d.setStyleSheet(f"background:{self._pal()['border']};border:none;")
        return d

    def _toggle_btn(self):
        b = QPushButton("›")
        b.setCursor(Qt.PointingHandCursor)
        b.setFixedSize(fs(22), fs(22))
        b.setStyleSheet(
            f"QPushButton{{background:transparent;color:{self._pal()['text_muted']};"
            f"border:none;font-size:{fs(15)}px;}}"
            f"QPushButton:hover{{color:{self._pal()['text']};}}")
        return b

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea{background:transparent;border:none;}")
        # 细滚动条：左栏本来就窄，粗滚动条会再挤掉十几像素把右边缘数字裁掉
        self._scroll.verticalScrollBar().setStyleSheet(
            "QScrollBar:vertical{width:8px;background:transparent;}"
            "QScrollBar::handle:vertical{background:%s;border-radius:4px;min-height:24px;}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
            % self._pal()["border"])
        content = QWidget()
        content.setStyleSheet(f"background:{self._pal()['canvas']};")
        content.setMinimumWidth(0)
        content.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._content = content
        lay = QVBoxLayout(content)
        # 右边多留一点：左栏与中栏之间的分割条会把紧贴边缘的数字压得不好看
        lay.setContentsMargins(4, 8, 8, 8)
        lay.setSpacing(8)
        # 窄栏时优先牺牲「等级·趋势」这类描述文字，保住分数与家数
        self._compact = None
        # 内容高度按布局真实所需走：否则滚动区把内容压到视口高，行高被压成几个像素
        # （三大指数三行会叠在一起），而不是出现滚动条。
        lay.setSizeConstraint(QLayout.SetMinimumSize)

        # 四大指数小表格（放贪恐之上：先看大盘再看情绪）
        # 四行三列：名称 | 点位+涨跌幅 | 上涨/下跌家数（红涨绿跌）
        lay.addWidget(self._header("四大指数"))
        grid = QGridLayout()
        # 列间距：名称与中间列之间要更宽（其它列间距的 1.5 倍），
        # 所以基础间距设 10，中间列容器再补 5px 左边距 → 实际 15px。
        col_gap = 10
        grid.setHorizontalSpacing(col_gap)
        grid.setVerticalSpacing(3)
        # 多余宽度统一放到最后一列（不可见的弹簧），这样三列的**可见间距是固定的**：
        # 名称↔中间列 = 1.5 × 中间列↔家数列（15px / 10px），不会再忽大忽小。
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 0)
        grid.setColumnStretch(2, 0)
        grid.setColumnStretch(3, 1)
        self._idx_name_lbls, self._idx_price_lbls, self._idx_pct_lbls = [], [], []
        self._idx_breadth_lbls = []
        for row, name in enumerate(_INDEX_NAMES):
            nl = _ShrinkLabel(name)
            nl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            nl.setMinimumWidth(0)
            pl = _ShrinkLabel("—")
            pl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            gl = _ShrinkLabel("—")
            gl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            # 上涨/下跌家数（红/绿）：需要富文本，单独一列贴右
            bl = _ShrinkLabel("")
            bl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            bl.setTextFormat(Qt.RichText)
            # 允许压窄：否则内容最小宽度顶满左栏，右侧数字会顶到分割条上
            for _lbl in (nl, pl, gl, bl):
                self._make_shrinkable(_lbl)
            # 点位与涨跌幅同占中间一格，靠右对齐成一列
            mid = QWidget()
            ml = QHBoxLayout(mid)
            ml.setContentsMargins(col_gap // 2, 0, 0, 0)
            ml.setSpacing(8)
            ml.addWidget(pl)
            ml.addWidget(gl)
            grid.addWidget(nl, row, 0)
            grid.addWidget(mid, row, 1)
            grid.addWidget(bl, row, 2)
            if row == 0:
                spacer = QWidget()          # 只有第一行放弹簧即可（列宽全局生效）
                spacer.setMinimumWidth(0)
                grid.addWidget(spacer, row, 3)
            self._idx_name_lbls.append(nl)
            self._idx_price_lbls.append(pl)
            self._idx_pct_lbls.append(gl)
            self._idx_breadth_lbls.append(bl)
        lay.addLayout(grid)
        lay.addWidget(self._divider())

        # 贪恐（可展开折线图）
        # 当日分数直接放标题行（原来单独占一行，白占高度）；等级/趋势跟在后面。
        fg_head = QHBoxLayout()
        fg_head.setSpacing(6)
        self._fg_header_lbl = self._header("贪恐指数 V2")
        fg_head.addWidget(self._fg_header_lbl)
        # 分数是左栏最关键的数字：放大到 24px（不加粗），窄栏时宁可隐藏
        # 后面的「等级·趋势」也不能把它裁掉。
        self._fg_score = _ShrinkLabel("—")
        # 分数不允许被压：直接给固定最小宽（按「000.0」字宽算），比 _ShrinkLabel
        # 的 sizePolicy 更稳——窄栏时先隐藏等级文字，分数始终完整。
        self._fg_score.setMinimumWidth(
            self._fg_score.fontMetrics().horizontalAdvance("000.0") + 6)
        fg_head.addWidget(self._fg_score)
        self._fg_level = _ShrinkLabel("")
        self._fg_level.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._make_shrinkable(self._fg_level)
        fg_head.addWidget(self._fg_level)
        fg_head.addStretch(1)
        self._fg_toggle = self._toggle_btn()
        self._fg_toggle.setToolTip("展开/收起贪恐折线图")
        self._fg_toggle.clicked.connect(self._toggle_score)
        fg_head.addWidget(self._fg_toggle)
        lay.addLayout(fg_head)
        self._gauge = _Gauge(self._pal())
        self._gauge.clicked.connect(self._toggle_score)
        lay.addWidget(self._gauge)
        self._score_box = QWidget()
        sb = QVBoxLayout(self._score_box)
        sb.setContentsMargins(0, 0, 0, 0)
        sb.setSpacing(4)
        self._score_ctrl = QHBoxLayout()
        self._score_ctrl.setSpacing(6)
        # 图例跟「1月 / V2」放在同一行右侧，省掉单独一行
        self._score_legend = QLabel("")
        self._score_legend.setTextFormat(Qt.RichText)
        self._score_legend.setWordWrap(False)
        self._score_ctrl.addStretch(1)
        self._score_ctrl.addWidget(self._score_legend)
        sb.addLayout(self._score_ctrl)
        self._score_box.setVisible(False)
        lay.addWidget(self._score_box)
        lay.addWidget(self._divider())

        # 涨跌停（可展开柱状图）
        # 涨停/封板率/跌停 直接贴在标题行，省掉单独一行
        lim_head = QHBoxLayout()
        lim_head.setSpacing(6)
        lim_head.addWidget(self._header("涨跌停"))
        # 家数合成「31/123」：左红（涨停）右绿（跌停），比「涨停 31 … 跌停 123」省一半宽度
        self._lim_nums = _ShrinkLabel("—")
        self._lim_nums.setTextFormat(Qt.RichText)
        self._make_shrinkable(self._lim_nums)
        lim_head.addWidget(self._lim_nums)
        self._lim_seal = _ShrinkLabel("封板率 —")
        self._make_shrinkable(self._lim_seal)
        lim_head.addWidget(self._lim_seal)
        lim_head.addStretch(1)
        self._lim_toggle = self._toggle_btn()
        self._lim_toggle.setToolTip("展开/收起涨跌停柱状图")
        self._lim_toggle.clicked.connect(self._toggle_limit)
        lim_head.addWidget(self._lim_toggle)
        lay.addLayout(lim_head)
        self._ratio = _RatioBar(self._pal())
        self._ratio.clicked.connect(self._toggle_limit)
        lay.addWidget(self._ratio)
        self._limit_box = QWidget()
        lb = QVBoxLayout(self._limit_box)
        lb.setContentsMargins(0, 0, 0, 0)
        lb.setSpacing(4)
        self._limit_ctrl = QHBoxLayout()
        self._limit_ctrl.setSpacing(6)
        # 图例跟在月份选择框右边（同一行），省掉单独一行
        self._limit_legend = QLabel("")
        self._limit_legend.setTextFormat(Qt.RichText)
        self._limit_legend.setWordWrap(False)
        self._limit_ctrl.addWidget(self._limit_legend)
        self._limit_ctrl.addStretch(1)
        lb.addLayout(self._limit_ctrl)
        self._limit_box.setVisible(False)
        lay.addWidget(self._limit_box)
        lay.addWidget(self._divider())

        # Top5 概念（单列两榜）+ 右侧手动刷新
        top_head = QHBoxLayout()
        top_head.setSpacing(6)
        top_head.addWidget(self._header("Top5 概念"))
        top_head.addStretch(1)
        self._concept_refresh_btn = QPushButton("刷新")
        self._concept_refresh_btn.setCursor(Qt.PointingHandCursor)
        self._concept_refresh_btn.setFixedHeight(fs(22))
        self._concept_refresh_btn.setStyleSheet(
            f"QPushButton{{background:transparent;color:{self._pal()['text_muted']};"
            f"border:none;font-size:{fs(12)}px;}}"
            f"QPushButton:hover{{color:{self._pal()['text']};}}"
            f"QPushButton:disabled{{color:{self._pal()['text_muted']};}}")
        self._concept_refresh_btn.setToolTip("立即抓一次同花顺概念板块指数，刷新下面的涨幅榜/跌幅榜")
        self._concept_refresh_btn.clicked.connect(self.conceptRefreshRequested.emit)
        top_head.addWidget(self._concept_refresh_btn)
        lay.addLayout(top_head)
        self._up_title = QLabel("涨幅榜")
        self._down_title = QLabel("跌幅榜")
        self._concept_lay = lay
        self._concept_names = {"up": [], "down": []}
        self._concept_row_layouts = {"up": [], "down": []}
        self._concept_expanded = ""
        self._concept_detail_res = None
        self._up_rows = self._add_concept_rows(lay, self._up_title, "up")
        self._down_rows = self._add_concept_rows(lay, self._down_title, "down")
        self._build_concept_detail()
        lay.addWidget(self._concept_detail)
        lay.addStretch(1)

        self._scroll.setWidget(content)
        outer.addWidget(self._scroll)
        self._build_engine()
        self._apply_static_styles()

    def _add_concept_rows(self, lay, title, kind="up"):
        title.setStyleSheet(
            f"color:{self._pal()['text_muted']};font-size:{fs(12)}px;")
        lay.addWidget(title)
        rows = []
        for i in range(_CONCEPT_TOP):
            row = QHBoxLayout()
            row.setSpacing(6)
            rk = _ShrinkLabel(f"{i + 1}")
            rk.setFixedWidth(fs(14))
            nl = _ClickLabel("")
            nl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            nl.setCursor(Qt.PointingHandCursor)
            nl.setToolTip("点击查看该概念的成分股")
            # 固定名称列宽：百分比排成一列（上下对齐），又不随分割条左右移动
            nl.setFixedWidth(fs(120))
            gl = _ClickLabel("")
            gl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            gl.setFixedWidth(fs(56))
            gl.setCursor(Qt.PointingHandCursor)
            gl.setToolTip("点击查看该概念的成分股")
            nl.clicked.connect(lambda k=kind, idx=i: self._on_concept_row_clicked(k, idx))
            gl.clicked.connect(lambda k=kind, idx=i: self._on_concept_row_clicked(k, idx))
            row.addWidget(rk)
            # 目的：百分比紧跟概念名，不再被拉伸到分割条边；拉宽左栏时数字不往右跑
            row.addWidget(nl)
            row.addWidget(gl)
            row.addStretch(1)
            lay.addLayout(row)
            self._concept_row_layouts[kind].append(row)
            rows.append((rk, nl, gl))
        return rows

    def _build_concept_detail(self):
        """Top5 概念 → 点某行后在行下方展开的「成分股」面板（默认隐藏）。"""
        self._concept_detail = QWidget()
        self._concept_detail.hide()
        dv = QVBoxLayout(self._concept_detail)
        dv.setContentsMargins(0, 2, 0, 4)
        dv.setSpacing(3)
        dh = QHBoxLayout()
        dh.setSpacing(6)
        self._concept_detail_title = QLabel("")
        dh.addWidget(self._concept_detail_title, 1)
        self._concept_detail_close = QPushButton("收起")
        self._concept_detail_close.setCursor(Qt.PointingHandCursor)
        self._concept_detail_close.setFixedHeight(fs(20))
        self._concept_detail_close.setStyleSheet(
            f"QPushButton{{background:transparent;color:{self._pal()['text_muted']};"
            f"border:none;font-size:{fs(13)}px;}}"
            f"QPushButton:hover{{color:{self._pal()['text']};}}")
        self._concept_detail_close.clicked.connect(self.collapse_concept_detail)
        dh.addWidget(self._concept_detail_close)
        dv.addLayout(dh)
        self._concept_detail_scroll = QScrollArea()
        self._concept_detail_scroll.setWidgetResizable(True)
        self._concept_detail_scroll.setFrameShape(QFrame.NoFrame)
        self._concept_detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._concept_detail_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}")
        self._concept_detail_inner = QWidget()
        self._concept_detail_rows = QVBoxLayout(self._concept_detail_inner)
        self._concept_detail_rows.setContentsMargins(0, 0, 0, 0)
        self._concept_detail_rows.setSpacing(2)
        self._concept_detail_scroll.setWidget(self._concept_detail_inner)
        dv.addWidget(self._concept_detail_scroll)
        self._concept_detail_scroll.setFixedHeight(fs(20))
        self._concept_detail_row_widgets = []

    def _on_concept_row_clicked(self, kind, idx):
        """点了 Top5 的某一行：展开它的成分股面板（再点同一行收起）。"""
        names = self._concept_names.get(kind) or []
        if idx < 0 or idx >= len(names):
            return
        name = str(names[idx] or "").strip()
        if not name:
            return
        if self._concept_expanded == name:
            self.collapse_concept_detail()
            return
        self._concept_expanded = name
        self._concept_detail_res = None
        self._concept_detail_title.setStyleSheet(
            f"color:{self._pal()['text_muted']};font-size:{fs(13)}px;")
        self._concept_detail_title.setText(f"{name} · 成分股")
        self._clear_concept_detail_rows()
        lbl = QLabel("正在获取成分股…")
        lbl.setStyleSheet(f"color:{self._pal()['text_muted']};font-size:{fs(13)}px;")
        self._concept_detail_rows.addWidget(lbl)
        self._concept_detail_scroll.setFixedHeight(fs(30))
        self._place_concept_detail(kind, idx)
        self.conceptClicked.emit(name)

    def _place_concept_detail(self, kind, idx):
        """把成分股面板挪到被点的那一行正下方。"""
        rows = self._concept_row_layouts.get(kind) or []
        if idx < 0 or idx >= len(rows):
            return
        # 先把面板从布局里摘掉再算行下标：insertWidget 移动已有 widget 时，
        # 下标会因“先移除后插入”而错一位（点第4行却展开到第5行下面 / 末尾留白）。
        self._concept_lay.removeWidget(self._concept_detail)
        i = self._concept_lay.indexOf(rows[idx])
        if i < 0:
            return
        self._concept_lay.insertWidget(i + 1, self._concept_detail)
        self._concept_detail.show()

    def collapse_concept_detail(self):
        self._concept_expanded = ""
        self._concept_detail.hide()

    def expanded_concept_name(self) -> str:
        return self._concept_expanded

    def _clear_concept_detail_rows(self):
        lay = self._concept_detail_rows
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._concept_detail_row_widgets = []

    def show_concept_members(self, res):
        """收到后台取回的成分股 → 渲染到展开面板（名字不匹配则忽略，防错位）。"""
        res = res if isinstance(res, dict) else {}
        name = str(res.get("name") or "")
        if not name or name != self._concept_expanded:
            return
        self._concept_detail_res = res
        self._clear_concept_detail_rows()
        pal = self._pal()
        muted = pal["text_muted"]
        self._concept_detail_title.setStyleSheet(
            f"color:{muted};font-size:{fs(13)}px;")
        err = res.get("error")
        if err:
            self._concept_detail_title.setText(f"{name} · 成分股")
            lbl = QLabel(f"获取失败：{err}")
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color:{muted};font-size:{fs(13)}px;")
            self._concept_detail_rows.addWidget(lbl)
            self._concept_detail_scroll.setFixedHeight(fs(46))
            return
        rows = res.get("rows") or []
        total = int(res.get("total") or len(rows))
        self._concept_detail_title.setText(f"{name} · 成分 {total} 只")
        if not rows:
            lbl = QLabel("该板块没有成分股数据")
            lbl.setStyleSheet(f"color:{muted};font-size:{fs(13)}px;")
            self._concept_detail_rows.addWidget(lbl)
            self._concept_detail_scroll.setFixedHeight(fs(30))
            return
        for r in rows:
            w = _ConceptMemberRow()
            code = str(r.get("code") or "")
            nm_text = str(r.get("name") or code or "")
            w.setToolTip("左键看 K 线；右键加入自选")
            hl = QHBoxLayout(w)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(6)
            nm = _ShrinkLabel(nm_text)
            nm.setStyleSheet(f"color:{pal['text']};font-size:{fs(13)}px;")
            cd = QLabel(code)
            cd.setStyleSheet(f"color:{muted};font-size:{fs(12)}px;")
            ptxt, pkey = format_pct(r.get("pct"))
            gl = QLabel(ptxt)
            gl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            gl.setStyleSheet(f"color:{self._color(pkey)};font-size:{fs(13)}px;")
            for _lb in (nm, cd, gl):
                _lb.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            hl.addWidget(nm, 1)
            hl.addWidget(cd)
            hl.addWidget(gl)
            w.clicked.connect(lambda c=code, n=nm_text: self.conceptStockClicked.emit(c, n))
            w.menu_requested.connect(
                lambda pos, c=code, n=nm_text: self.conceptStockMenuRequested.emit(c, n, pos))
            self._concept_detail_rows.addWidget(w)
            self._concept_detail_row_widgets.append(w)
        n = min(len(rows), 8)
        self._concept_detail_scroll.setFixedHeight(max(fs(22), n * fs(21) + 4))

    def _build_engine(self):
        """复用 EmotionPanel 作图表引擎，把 score/limit 图与控制行嵌进分区。"""
        try:
            from ui.emotion_panel import EmotionPanel
            self._engine = EmotionPanel(
                is_dark=self._is_dark, data_dir=self._data_dir,
                provider=self._provider, v1_loader=self._v1_loader,
                log_cb=self._log_cb, settings=self._settings, auto_refresh=False)
        except Exception as e:
            if self._log_cb:
                self._log_cb(f"[总览] 图表引擎初始化失败: {e}")
            self._engine = None
            return
        eng = self._engine
        # 精简回看范围（去掉「自定义」，内联不需要日期框）
        rc = eng._range_combo
        idx = rc.findText("自定义")
        if idx >= 0:
            rc.removeItem(idx)
        # 新建干净图控件替换引擎引用：原图挂在引擎隐藏的页签里，直接搬运会带上
        # 「隐藏」状态导致展开后图塌掉；新控件无此包袱，渲染/持久化仍走引擎。
        from ui.timeseries_plot import _EmotionPlot
        score_plot = _EmotionPlot()
        limit_plot = _EmotionPlot()
        for key, fresh in (("score", score_plot), ("limit", limit_plot)):
            old = eng._plots.get(key)
            eng._plots[key] = fresh
            fresh._view_changed_cb = lambda k=key: eng._on_view_changed(k)
            fresh._view_reset_cb = lambda k=key: eng._on_view_reset(k)
            if old is not None:
                old.deleteLater()
        score_plot.setFixedHeight(scaled_size(_CHART_H))
        limit_plot.setFixedHeight(scaled_size(_CHART_H))
        # 图控件默认 QSizePolicy.Ignored（原面板为省宽度用），放进滚动区后垂直方向会被
        # 压缩成一条缝；这里改成「水平伸展、垂直固定」，固定高度才真正生效。
        for _p in (score_plot, limit_plot):
            _p.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            _p.setMinimumHeight(scaled_size(_CHART_H))
            _p.setMaximumHeight(scaled_size(_CHART_H))
        # 折线控制行：回看范围 + 曲线（V2/V1）
        # 插到最前面：布局末尾已经有「弹簧 + 图例」，插后面会让图例跑到选择框左边
        self._score_ctrl.insertWidget(0, rc)
        self._score_ctrl.insertWidget(1, eng._curve_combo)
        self._score_box.layout().addWidget(score_plot)
        # 柱状控制行：独立回看范围（与折线同步）
        self._limit_range = QComboBox()
        self._limit_range.addItems(list(_RANGE_ITEMS))
        self._limit_range.setCurrentText(rc.currentText())
        self._limit_ctrl.insertWidget(0, self._limit_range)   # 月份框在图例左边
        self._limit_box.layout().addWidget(limit_plot)
        rc.currentTextChanged.connect(self._sync_limit_range)
        self._limit_range.currentTextChanged.connect(self._sync_score_range)
        eng.apply_theme(self._is_dark)   # 给新图控件下发主题

    def _sync_limit_range(self, text):
        if self._limit_range.currentText() != text:
            self._limit_range.blockSignals(True)
            self._limit_range.setCurrentText(text)
            self._limit_range.blockSignals(False)

    def _sync_score_range(self, text):
        rc = self._engine._range_combo if self._engine else None
        if rc is not None and rc.currentText() != text:
            rc.setCurrentText(text)

    def _update_legends(self):
        """图表下方图例行：折线用线段、柱状用色块，单看颜色就能对上，不写「右轴」。"""
        if self._engine is None:
            return
        tp = self._pal()
        for key, lbl in (("score", self._score_legend), ("limit", self._limit_legend)):
            plot = self._engine._plots.get(key)
            items = plot.legend_items(with_kind=True) if plot is not None else []
            if not items:
                lbl.setText("")
                lbl.setVisible(False)
                continue
            parts = []
            for name, color, _is_right, kind in items:
                glyph = "&#9632;" if kind == "bar" else "&#9473;&#9473;"
                parts.append(f'<span style="color:{color}">{glyph}</span>&nbsp;{name}')
            lbl.setText("&nbsp;&nbsp;&nbsp;".join(parts))
            lbl.setStyleSheet(
                f"color:{tp['text_muted']};font-size:{fs(11)}px;")
            lbl.setVisible(True)

    # ── 展开/收起 ───────────────────────────────────────────────────────
    def _toggle_score(self):
        self._score_expanded = not self._score_expanded
        self._gauge.setVisible(not self._score_expanded)
        self._score_box.setVisible(self._score_expanded)
        self._fg_toggle.setText("∧" if self._score_expanded else "›")
        if self._score_expanded and self._engine is not None:
            self._engine.refresh()
            self._update_legends()

    def _toggle_limit(self):
        self._limit_expanded = not self._limit_expanded
        self._ratio.setVisible(not self._limit_expanded)
        self._limit_box.setVisible(self._limit_expanded)
        self._lim_toggle.setText("∧" if self._limit_expanded else "›")
        if self._limit_expanded and self._engine is not None:
            self._engine.refresh()
        self._update_legends()

    def set_concept_refreshing(self, busy: bool) -> None:
        """Top5 概念右边的「刷新」按钮：刷新中禁用并显示「刷新中…」。"""
        btn = getattr(self, "_concept_refresh_btn", None)
        if btn is None:
            return
        btn.setEnabled(not busy)
        btn.setText("刷新中…" if busy else "刷新")

    # ── 样式 ────────────────────────────────────────────────────────────
    def _apply_static_styles(self):
        pal = self._pal()
        muted = pal["text_muted"]
        for lbl, text in getattr(self, "_header_labels", ()):
            self._paint_header(lbl, text)
        for rk, _nl, _gl in self._up_rows + self._down_rows:
            rk.setStyleSheet(f"color:{muted};font-size:{fs(13)}px;")
        # 两个月份选择框样式保持一致（贪恐用引擎自带那个、涨跌停是自建那个）
        combo_qss = (
            f"QComboBox {{ background: {pal['surface_raised']}; color: {pal['text']};"
            f" border: 1px solid {pal['border']}; border-radius: 4px;"
            f" padding: 0 6px; font-size: {fs(12)}px; }}"
            f"QComboBox QAbstractItemView {{ background: {pal['surface_raised']};"
            f" color: {pal['text']}; }}")
        for cb in (getattr(self, "_limit_range", None),
                   getattr(getattr(self, "_engine", None), "_range_combo", None),
                   getattr(getattr(self, "_engine", None), "_curve_combo", None)):
            if cb is not None:
                cb.setStyleSheet(combo_qss)
        self._gauge.set_palette(pal)
        self._ratio.set_palette(pal)
        self._content.setStyleSheet(f"background:{pal['canvas']};")
        for b in (self._fg_toggle, self._lim_toggle):
            b.setStyleSheet(
                f"QPushButton{{background:transparent;color:{muted};border:none;"
                f"font-size:{fs(15)}px;}}"
                f"QPushButton:hover{{color:{pal['text']};}}")
        rb = getattr(self, "_concept_refresh_btn", None)
        if rb is not None:                      # 换肤时同步「刷新」按钮颜色
            rb.setStyleSheet(
                f"QPushButton{{background:transparent;color:{muted};border:none;"
                f"font-size:{fs(12)}px;}}"
                f"QPushButton:hover{{color:{pal['text']};}}"
                f"QPushButton:disabled{{color:{muted};}}")

    def _color(self, key):
        return self._pal()[_PCT_COLOR.get(key, "text_muted")]

    def _level_color(self, score):
        pal = self._pal()
        if score is None:
            return pal["text_muted"]
        s = float(score)
        if s < 20:
            return pal["success"]
        if s > 80:
            return pal["danger"]
        return pal["warn"]

    # ── 数据刷新 ────────────────────────────────────────────────────────
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_compact()

    def _update_compact(self):
        """按可用宽度决定是否隐藏「等级·趋势」：窄栏里它会把贪恐分数挤没。

        阈值用实际文字宽度算：标题 + 分数 + 箭头 + 间距放得下才显示等级。
        """
        level = getattr(self, "_fg_level", None)
        score = getattr(self, "_fg_score", None)
        header = getattr(self, "_fg_header_lbl", None)
        toggle = getattr(self, "_fg_toggle", None)
        scroll = getattr(self, "_scroll", None)
        if level is None or scroll is None:
            return
        avail = scroll.viewport().width() or self.width()
        if avail <= 0:
            return
        need = 0
        for w in (header, score, toggle):
            if w is not None:
                need += w.sizeHint().width()
        need += 3 * 6 + 12                       # 行内间距 + 卡片左右边距
        level_need = level.sizeHint().width()
        compact = avail < need + level_need      # 放不下等级文字 → 只说分数
        if compact == self._compact:
            return
        self._compact = compact
        level.setVisible(not compact)
        if toggle is not None and header is not None:
            header.setToolTip("" if not compact else level.text())

    def refresh(self, data=None):
        if data is not None:
            self._last_data = data
        data = self._last_data or {}
        pal = self._pal()
        muted = pal["text_muted"]
        fg_color = pal["text"]

        fg = data.get("fear_greed") or {}
        score = fg.get("score")
        self._fg_score.setText(f"{score:.1f}" if score is not None else "—")
        # 关键数字放大到 24px、不加粗（用户要求）；颜色仍按情绪档位走。
        self._fg_score.setStyleSheet(f"color:{fg_color};font-size:{fs(24)}px;")
        # 字号是样式表给的：构造时按默认字号算的最小宽偏小，套上 24px 后必须按
        # 当前字体的字宽重算，否则窄栏里「30.2」会被裁成半个数字。
        self._fg_score.ensurePolished()
        self._fg_score.setMinimumWidth(
            self._fg_score.fontMetrics().horizontalAdvance("000.0") + 6)
        level = fg.get("level") or ""
        trend = fg.get("trend") or ""
        # 分隔点两侧不留空格：窄栏里这几个空格的宽度足够把分数挤掉
        self._fg_level.setText(level + (f"·{trend}" if trend else ""))
        self._fg_level.setStyleSheet(
            f"color:{self._level_color(score)};font-size:{fs(12)}px;")
        self._gauge.set_score(score)

        indices = data.get("indices") or []
        # 按「名称」匹配，绝不能按位置：某个指数缺数据时（如本地没有创业板 .day），
        # 按位置填会把下面的指数整体错位（创业板串到沪深300的数据、最后一行变空）。
        by_name = {}
        for item in indices:
            key = str(item.get("name") or "").strip()
            if key:
                by_name[key] = item
        for i, idx_name in enumerate(_INDEX_NAMES):
            it = by_name.get(idx_name) or {}
            self._idx_name_lbls[i].setStyleSheet(
                f"color:{fg_color};font-size:{fs(13)}px;")
            price = it.get("price")
            self._idx_price_lbls[i].setText(
                f"{price:.2f}" if price is not None else "—")
            ptxt, pkey = format_pct(it.get("pct"))
            self._idx_pct_lbls[i].setText(ptxt)
            # 有值/无值只在颜色上区分，字号字重保持一致，避免「字体不一致」的观感
            self._idx_price_lbls[i].setStyleSheet(
                f"color:{fg_color if price is not None else muted};font-size:{fs(13)}px;")
            self._idx_pct_lbls[i].setStyleSheet(
                f"color:{self._color(pkey) if it.get('pct') is not None else muted};"
                f"font-size:{fs(13)}px;")
            # 上涨/下跌家数：红涨绿跌，中间斜杠走弱化色
            up = it.get("up")
            down = it.get("down")
            if up is None or down is None:
                self._idx_breadth_lbls[i].setText("")
            else:
                # 固定列宽的小表格：让 4 行的 / 上下对齐（数字位数不同也不歪）
                self._idx_breadth_lbls[i].setText(
                    f'<table cellspacing="0" cellpadding="0" border="0"><tr>'
                    f'<td align="right" width="28"><span style="color:{pal["danger"]}">{int(up)}</span></td>'
                    f'<td align="center" width="8"><span style="color:{muted}">/</span></td>'
                    f'<td align="left" width="28"><span style="color:{pal["success"]}">{int(down)}</span></td>'
                    f'</tr></table>')
            # 家数与上面几个数字同字号、同字重，只是颜色区分涨跌
            self._idx_breadth_lbls[i].setStyleSheet(f"font-size:{fs(13)}px;")

        lim = data.get("limit") or {}
        up, down = int(lim.get("up") or 0), int(lim.get("down") or 0)
        lf = format_limit(lim.get("up"), lim.get("down"), lim.get("seal_rate"))
        if up or down:
            # 家数是左栏关键数字：放大到 16px（不加粗），红涨绿跌配色不变。
            self._lim_nums.setText(
                f'<span style="color:{pal["danger"]};font-size:{fs(16)}px">{up}</span>'
                f'<span style="color:{muted};font-size:{fs(14)}px">/</span>'
                f'<span style="color:{pal["success"]};font-size:{fs(16)}px">{down}</span>')
        else:
            self._lim_nums.setText("—")
        self._lim_nums.setStyleSheet("")   # 字号已写进富文本，不再整段加粗
        self._lim_seal.setText(f"封板率 {lf['seal']}")
        self._lim_seal.setStyleSheet(f"color:{muted};font-size:{fs(12)}px;")
        self._ratio.set_counts(up, down)

        concept = data.get("concept") or {}
        self._fill_concept(self._up_rows, concept.get("up") or [], "up")
        self._fill_concept(self._down_rows, concept.get("down") or [], "down")
        self._apply_static_styles()
        if self._engine is not None:
            self._engine.refresh()
            self._update_legends()
        self._compact = None            # 文字变了（分数位数不同），重新判定一次
        self._update_compact()

    def _fill_concept(self, rows, items, kind=None):
        if kind is not None:
            self._concept_names[kind] = [str(it[0]) for it in items] if items else []
        fg_color = self._pal()["text"]
        for i, (rk, nl, gl) in enumerate(rows):
            if i < len(items):
                name, pct = items[i]
                ptxt, pkey = format_pct(pct)
                nl.setText(str(name))
                nl.setStyleSheet(f"color:{fg_color};font-size:{fs(14)}px;")
                gl.setText(ptxt)
                # 与四大指数的数字同字号、同字重（12px 加粗在缩放后容易发虚）
                gl.setStyleSheet(
                    f"color:{self._color(pkey)};font-size:{fs(14)}px;")
            else:
                nl.setText("")
                gl.setText("")

    # ── 主窗口接线兼容（盘中快照/换肤/导航）─────────────────────────────
    def set_intraday_snap(self, snap):
        if self._engine is not None:
            self._engine.set_intraday_snap(snap)

    def set_tab(self, key):
        # 导航页签已移除；保留兼容入口：greed/limit 展开对应图表
        if key in ("greed", "score") and not self._score_expanded:
            self._toggle_score()
        elif key == "limit" and not self._limit_expanded:
            self._toggle_limit()

    def apply_theme(self, is_dark):
        self._is_dark = is_dark
        for d in self.findChildren(QFrame):
            if d.frameShape() == QFrame.HLine:
                d.setStyleSheet(f"background:{self._pal()['border']};border:none;")
        if self._engine is not None:
            self._engine.apply_theme(is_dark)
        self.refresh(self._last_data)
        if self._concept_expanded and self._concept_detail_res:
            self.show_concept_members(self._concept_detail_res)
