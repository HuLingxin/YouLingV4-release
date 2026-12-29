# -*- coding: utf-8 -*-
"""设置弹窗（原 ui/main_window.py 内的 SettingsDialog）。

独立成模块的目的只是给主窗口瘦身：主窗口原先一个文件同时装「主窗口 + 设置弹窗 +
各后台 Worker」，拆分后本文件只管设置这一件事。
ui.main_window 仍再导出 SettingsDialog，既有调用点与测试无需改动。
"""
import json

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSpinBox, QTabWidget,
    QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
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
# 设置页「网络」分组的出口模式下拉：(显示文案, domain/net_egress 的模式值)
# 四种模式的含义见 domain/net_egress.py 顶部注释；「自动」为默认档。
_NET_MODE_ITEMS = (
    ("自动（推荐）", net_egress.MODE_AUTO),
    ("直连", net_egress.MODE_DIRECT),
    ("跟随系统代理", net_egress.MODE_SYSTEM),
    ("自定义代理", net_egress.MODE_MANUAL),
)

class SettingsDialog(QDialog):
    """分类设置弹窗 — QTabWidget 六大标签页。"""

    def __init__(self, main_window, parent=None, initial_tab=""):
        super().__init__(parent or main_window)
        self._mw = main_window
        self._s = main_window._settings
        self._initial_tab = str(initial_tab or "")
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
        main_window._update_dialog = self
        self.finished.connect(lambda _result: self._save_dialog_size())
        self.finished.connect(lambda _result: setattr(main_window, "_update_dialog", None))


    def _sync_scheduler_filters(self):
        """同步选股范围和分时段策略到定时调度器。"""
        if not self.scheduler:
            return
        prefixes = self._build_prefixes()
        self.scheduler.set_prefixes(prefixes)
        exclude_st = not self._settings.value("inc_st", False, type=bool)
        exclude_xst = not self._settings.value("inc_xst", False, type=bool)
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
        return theme_tokens.palette(self._s.value("theme", "浅色") == "深色")

    def _new_group(self, title):
        """新建字段集分组并登记，供 _style_settings_groups 统一描色。"""
        grp = FieldsetGroupBox(title)
        self._groups.append(grp)
        return grp

    def _page_layout(self, page):
        """标签页统一内边距与行距；内容随后由 _add_scroll_tab 包进滚动区。"""
        lay = QVBoxLayout(page)
        m = scaled_size(theme_tokens.SPACE["lg"])
        lay.setContentsMargins(m, m, m, m)
        lay.setSpacing(scaled_size(theme_tokens.SPACE["md"]))
        return lay

    def _add_scroll_tab(self, page, title):
        """加标签页：内容外套滚动区，窗口矮 / 字体放大时不再裁切。"""
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setWidget(page)
        sa.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._tabs.addTab(sa, title)

    def _form(self):
        """分组内表单：行距 8、标签列距 16，与数据维护页一致。"""
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(scaled_size(theme_tokens.SPACE["lg"]))
        form.setVerticalSpacing(scaled_size(theme_tokens.SPACE["sm"]))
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
        self._tabs = QTabWidget()
        main_lay.addWidget(self._tabs)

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
        conn_form.addRow("TDX路径:", row1)

        self._ds_combo = QComboBox()
        self._ds_combo.addItems(["Eltdx", "TDX"])
        self._ds_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_combo"]))
        conn_form.addRow("数据引擎:", self._ds_combo)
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
        ds_btn_row.addStretch()
        self._ds_key_group.layout().addLayout(ds_btn_row)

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
        perf_form.addRow("性能模式:", self._perf_combo)
        self._perf_group.layout().addLayout(perf_form)
        t1.addWidget(self._perf_group)

        # --- 启动：开机自启动 + 自启动时的窗口方式（互斥，必选其一）---
        self._startup_group = self._new_group("启动")
        startup_form = self._form()
        self._autostart_check = QCheckBox("开机自启动")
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
        startup_form.addRow("启动方式:", boot_row)
        self._startup_group.layout().addLayout(startup_form)
        t1.addWidget(self._startup_group)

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
        net_form.addRow("出口模式:", self._net_mode_combo)

        self._net_proxy_edit = QLineEdit()
        self._net_proxy_edit.setPlaceholderText("http://127.0.0.1:7890")
        self._net_proxy_edit.setToolTip(
            "仅「自定义代理」使用；可带用户名密码，日志里会自动打码隐藏。")
        net_form.addRow("代理地址:", self._net_proxy_edit)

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
        self._add_scroll_tab(tab1, "数据源与性能")

        # --- Tab2: 选股范围 ---
        tab2 = QWidget()
        t2 = self._page_layout(tab2)
        self._board_group = self._new_group("板块范围")
        board_grid = QGridLayout()
        board_grid.setHorizontalSpacing(scaled_size(theme_tokens.SPACE["md"]))
        board_grid.setVerticalSpacing(scaled_size(theme_tokens.SPACE["sm"]))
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
        t2.addStretch()
        self._add_scroll_tab(tab2, "选股范围")

        # --- Tab3: 策略参数 ---
        tab_params = QWidget()
        t_params = self._page_layout(tab_params)
        self._param_group = self._new_group("策略参数")
        params_lay = QVBoxLayout()
        params_lay.setContentsMargins(0, 0, 0, 0)
        params_lay.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        self._param_group.layout().addLayout(params_lay)
        self._strategy_params_layout = params_lay  # 保存引用以便刷新
        t_params.addWidget(self._param_group)
        t_params.addStretch()
        self._add_scroll_tab(tab_params, "策略参数")

        # --- Tab4: K线图表 ---
        tab_kline = QWidget()
        t_kline = self._page_layout(tab_kline)
        self._ma_group = self._new_group("均线")
        self._chk_ma = QCheckBox("显示均线 (MA)")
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
        adj_form.addRow("复权模式:", self._adj_combo)
        self._kline_show_group.layout().addLayout(adj_form)

        self._chk_mp = QCheckBox("显示中点连线 (MP)")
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
        bars_form.addRow("显示根数:", self._kline_bars_combo)
        self._kline_show_group.layout().addLayout(bars_form)
        t_kline.addWidget(self._kline_show_group)
        t_kline.addStretch()
        self._add_scroll_tab(tab_kline, "K线图表")

        # --- Tab5: 推送通知 ---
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
        token_btn_row.addStretch()
        self._channel_group.layout().addLayout(token_btn_row)
        t_push.addWidget(self._channel_group)

        self._push_img_group = self._new_group("K线图附件")
        self._chk_push_image = QCheckBox("推送附带近20日K线图（需 PushPlus 会员）")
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
        self._add_scroll_tab(tab_push, "推送通知")

        # --- Tab6: 外观 ---
        tab_look = QWidget()
        t_look = self._page_layout(tab_look)
        self._look_group = self._new_group("字体与主题")
        ft = self._form()
        self._font_scale_spin = QSpinBox()
        self._font_scale_spin.setRange(80, 150)
        self._font_scale_spin.setValue(100)
        self._font_scale_spin.setSuffix("%")
        self._font_scale_spin.setSingleStep(5)
        self._font_scale_spin.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_num"]))
        ft.addRow("字体缩放:", self._font_scale_spin)
        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["浅色", "深色"])
        self._theme_combo.setMaximumWidth(scaled_size(theme_tokens.SIZE["field_narrow"]))
        ft.addRow("主题颜色:", self._theme_combo)
        self._look_group.layout().addLayout(ft)
        t_look.addWidget(self._look_group)
        t_look.addStretch()
        self._add_scroll_tab(tab_look, "外观")

        # --- Tab7: 更新 ---
        tab_update = QWidget()
        t_update = self._page_layout(tab_update)
        self._update_group = self._new_group("版本与令牌")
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
        update_form.addRow("更新令牌:", self._update_token_edit)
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
        self._add_scroll_tab(tab_update, "更新")

        # --- 底部按钮 ---
        self._style_settings_groups()
        btn_row = QHBoxLayout()
        btn_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))
        btn_row.addStretch()
        btn_ok = QPushButton("保存")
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

    def _style_settings_groups(self):
        """所有字段集分组统一按 token 描色/定字号（与数据维护页同一档）。"""
        tp = self._tokens_now()
        for group in getattr(self, "_groups", []):
            group.set_border_color(tp["border"])
            group.set_title_color(tp["text"])
            group.set_background_color(tp["canvas"])
            group.set_title_font_size(fs(theme_tokens.FONT["title"]))
            group.set_content_font_size(fs(theme_tokens.FONT["base"]))

    def _restore_dialog_size(self):
        width = self._s.value("settings_dialog_width", 640, type=int)
        height = self._s.value("settings_dialog_height", 520, type=int)
        self.resize(max(1, int(width or 640)), max(1, int(height or 520)))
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
        boot_min = bool(self._s.value("startup/minimized", False, type=bool))
        self._autostart_check.setChecked(autostart.is_enabled() if autostart_ok else False)
        self._autostart_check.setEnabled(autostart_ok)
        if not autostart_ok:
            self._autostart_check.setToolTip("仅 Windows 支持开机自启动")
        elif self._autostart_check.isChecked():
            self._autostart_check.setToolTip(
                "已开启。当前启动项：\n" + autostart.command_for(ROOT_DIR, boot_min))
        self._boot_min_check.setChecked(boot_min)
        self._boot_max_check.setChecked(not boot_min)
        ds = self._s.value("data_source", "Eltdx")
        if ds in ("MiniQmt", "PyTdx", "Mootdx"):
            ds = "Eltdx"
            self._s.setValue("data_source", ds)
        idx = self._ds_combo.findText(ds)
        if idx >= 0: self._ds_combo.setCurrentIndex(idx)
        elif ds not in ("Eltdx", "TDX"):
            self._ds_combo.setCurrentIndex(0)

        perf = self._s.value("perf_mode", "自动")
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

        adj = self._s.value("adj_mode", "前复权")
        idx = self._adj_combo.findText(adj)
        if idx >= 0: self._adj_combo.setCurrentIndex(idx)

        self._chk_sh.setChecked(self._s.value("inc_sh", True, type=bool))
        self._chk_sz.setChecked(self._s.value("inc_sz", True, type=bool))
        self._chk_cy.setChecked(self._s.value("inc_cy", True, type=bool))
        self._chk_kc.setChecked(self._s.value("inc_kc", False, type=bool))
        self._chk_st.setChecked(self._s.value("inc_st", False, type=bool))
        self._chk_xst.setChecked(self._s.value("inc_xst", False, type=bool))

        self._chk_ma.setChecked(self._s.value("ma_enabled", True, type=bool))
        ma_str = self._s.value("ma_periods", "5,10,20,60") or "5,10,20,60"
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
        self._chk_mp.setChecked(self._s.value("mp_enabled", True, type=bool))
        bars = str(self._s.value("kline_view_bars", "") or "").strip()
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

        fs = self._s.value("font_scale", 100, type=int)
        self._font_scale_spin.setValue(fs)

        self._chk_push_image.setChecked(self._s.value("push_image_enabled", True, type=bool))
        self._push_secret_edit.setText(self._s.value("pushplus_image_secret", "") or "")

        theme = self._s.value("theme", "浅色")
        ti = self._theme_combo.findText(theme)
        if ti >= 0: self._theme_combo.setCurrentIndex(ti)


    def _on_accept(self):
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
