# -*- coding: utf-8 -*-
"""任务配置弹窗 — 定时调度设置、任务开关、手动触发。"""
from PyQt5.QtWidgets import (
    QMessageBox,
    QDialog, QVBoxLayout, QHBoxLayout,
    QCheckBox, QComboBox, QPushButton, QLabel,
    QScrollArea, QWidget, QTimeEdit, QSpinBox,
)
from PyQt5.QtCore import QTime, QThread, pyqtSignal
from ui.fieldset import FieldsetGroupBox
from ui.utils import scaled_size, fs, disable_scroll_on_selectors, disable_selector_wheel
from ui.settings_schema import get_setting
import threading


class SchedWorker(QThread):
    """Background scheduler task runner with heartbeat progress."""
    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal(str)  # task_id
    sig_progress = pyqtSignal(int, int)

    def __init__(self, task_id, fn, parent=None):
        super().__init__(parent)
        self.task_id = task_id
        self.fn = fn
        self._heartbeat_interval = 15.0

    def run(self):
        stop_event = threading.Event()
        heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            args=(stop_event,),
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            self.fn()
        except Exception as e:
            self.sig_log.emit(f"[{self.task_id}] 异常: {e}")
        finally:
            stop_event.set()
            self.sig_done.emit(self.task_id)

    def _heartbeat_loop(self, stop_event):
        while not stop_event.wait(self._heartbeat_interval):
            self.sig_progress.emit(0, 0)



class TaskConfigDialog(QDialog):
    """定时任务配置弹窗。"""

    TASKS = [
        {"id": "data_sync",    "name": "数据下载",       "icon": "⬇"},
        {"id": "post_market",  "name": "盘后预筛选",     "icon": "🔍"},
    ]

    def __init__(self, main_window, parent=None):
        super().__init__(parent or main_window)
        self._mw = main_window
        self._s = main_window._settings
        self.setWindowTitle("任务配置")
        self.setMinimumSize(620, 860)
        self.resize(700, 980)
        saved_w = self._s.value("ui/task_config/width", 700, type=int)
        saved_h = self._s.value("ui/task_config/height", 980, type=int)
        self.resize(max(saved_w, self.minimumWidth()), max(saved_h, self.minimumHeight()))
        self._worker = None
        self._WORKER_SPECS = {
            "data_sync": ("数据下载", "download", 3),
            "download_screen": ("数据下载", "download", 3),
            "post_market": ("盘后预筛选", "prefilter", 2),
            "intraday": ("盘中推送", "general", 1),
        }
        self._init_ui()
        disable_scroll_on_selectors(self)
        self._load()

    def _save_size(self):
        self._s.setValue("ui/task_config/width", max(self.width(), self.minimumWidth()))
        self._s.setValue("ui/task_config/height", max(self.height(), self.minimumHeight()))

    def closeEvent(self, event):
        self._save_size()
        self._detach_running_worker()
        super().closeEvent(event)

    def _start_worker(self, worker, task_id: str) -> bool:
        name, kind, weight = self._WORKER_SPECS.get(
            task_id, (task_id, "general", 1))
        track = getattr(self._mw, "_track_task", None)
        if track is None:
            self._worker = worker
            worker.start()
            return True
        if track(name, kind=kind, weight=weight, thread=worker) is None:
            self._mw._log(f"[task] {name} busy, skipped")
            return False
        self._worker = worker
        worker.start()
        return True

    def _detach_running_worker(self):
        worker = self._worker
        if worker is None or not worker.isRunning():
            return
        try:
            worker.sig_done.disconnect()
        except TypeError:
            pass
        try:
            worker.sig_log.disconnect(self._mw._log)
        except TypeError:
            pass
        worker.sig_done.connect(self._mw._log)
        worker.sig_log.connect(self._mw._log)
        self._mw._task_config_worker = worker
        self._worker = None
        self._mw._log("[task] dialog closed, task continues in background")

    def _style_fieldset(self, grp):
        is_dark = str(get_setting(self._s, "theme")) == "深色"
        if is_dark:
            border = "#3d444d"; title = "#e6edf3"
        else:
            border = "#c6cdd3"; title = "#24292f"
        grp.set_border_color(border)
        grp.set_title_color(title)
        grp.set_background_color(self.palette().window().color().name())
        grp.set_title_font_size(fs(14))
        grp.set_content_font_size(fs(13))

    def _init_ui(self):
        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(14, 14, 14, 14)
        main_lay.setSpacing(scaled_size(24))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 2, 0)
        lay.setSpacing(scaled_size(24))

        # ── 公共区 ──
        self._chk_enabled = QCheckBox("启用自动任务调度")
        self._chk_enabled.setStyleSheet(f"font-size: {fs(15)}px; font-weight: bold;")
        lay.addWidget(self._chk_enabled)

        strat_row = QHBoxLayout()
        strat_row.setSpacing(scaled_size(8))
        strat_row.addWidget(QLabel("默认策略:"))
        self._strat_combo = QComboBox()
        self._strat_combo.addItems(list(self._mw._strategies.keys()))
        disable_selector_wheel(self._strat_combo)
        strat_row.addWidget(self._strat_combo, 1)
        lay.addLayout(strat_row)

        # ── 推送任务 ──
        push_group = FieldsetGroupBox("推送任务")
        self._style_fieldset(push_group)
        pgl = push_group.layout()
        pgl.setSpacing(scaled_size(10))
        self._push_layout = QVBoxLayout()
        self._push_layout.setSpacing(scaled_size(8))
        pgl.addLayout(self._push_layout)
        self._push_rows = []

        push_btn_row = QHBoxLayout()
        btn_add_push = QPushButton("+ 添加推送策略")
        btn_add_push.setMinimumHeight(scaled_size(32))
        btn_add_push.clicked.connect(self._on_add_push_row)
        push_btn_row.addWidget(btn_add_push)
        push_btn_row.addStretch()
        btn_push_now = QPushButton("立即推送")
        btn_push_now.setMinimumHeight(scaled_size(32))
        btn_push_now.clicked.connect(self._on_push_now)
        push_btn_row.addWidget(btn_push_now)
        self._push_layout.addLayout(push_btn_row)

        raw = self._s.value("pushplus_tokens", "")
        try:
            import json as _j
            toks = _j.loads(raw) if raw else []
            count = len([t for t in toks if t.get("token")])
        except Exception:
            count = 0
        info = f"推送渠道: {count} 个" if count > 0 else "推送渠道: 未配置"
        self._push_token_lbl = QLabel(info)
        self._push_token_lbl.setStyleSheet(f"color: gray; font-size: {fs(11)}px;")
        self._push_layout.addWidget(self._push_token_lbl)
        lay.addWidget(push_group)

        # ── 数据任务 ──
        data_group = FieldsetGroupBox("数据任务")
        self._style_fieldset(data_group)
        dgl = data_group.layout()
        dgl.setSpacing(scaled_size(10))
        self._task_widgets = {}
        for task in self.TASKS:
            dgl.addWidget(self._build_task_card(task))

        pre_grp = FieldsetGroupBox("策略预筛选")
        self._style_fieldset(pre_grp)
        self._pre_layout = pre_grp.layout()
        self._pre_layout.setSpacing(scaled_size(8))
        self._pre_rows = []

        pre_btn_row = QHBoxLayout()
        btn_add_pre = QPushButton("+ 添加预筛选策略")
        btn_add_pre.setMinimumHeight(scaled_size(32))
        btn_add_pre.clicked.connect(self._on_add_pre_row)
        pre_btn_row.addWidget(btn_add_pre)
        pre_btn_row.addStretch()
        self._pre_layout.addLayout(pre_btn_row)
        dgl.addWidget(pre_grp)

        minute_grp = FieldsetGroupBox("分钟线")
        self._style_fieldset(minute_grp)
        ml = minute_grp.layout()
        ml.setSpacing(scaled_size(8))
        self._minute_chk = QCheckBox("自动下载分钟线")
        self._minute_chk.setChecked(False)
        ml.addWidget(self._minute_chk)
        self._idle_boost_chk = QCheckBox("空闲时自动加速分钟下载（60 秒无键鼠输入时提速，回来后降速）")
        self._idle_boost_chk.setChecked(True)
        ml.addWidget(self._idle_boost_chk)
        period_row = QHBoxLayout()
        period_row.setSpacing(scaled_size(8))
        period_row.addWidget(QLabel("下载周期:"))
        self._minute_cb_1 = QCheckBox("1分钟")
        self._minute_cb_1.setChecked(True)
        self._minute_cb_15 = QCheckBox("15分钟")
        self._minute_cb_15.setChecked(True)
        period_row.addWidget(self._minute_cb_1)
        period_row.addWidget(self._minute_cb_15)
        period_row.addStretch()
        ml.addLayout(period_row)
        depth_row = QHBoxLayout()
        depth_row.setSpacing(scaled_size(8))
        depth_row.addWidget(QLabel("历史深度(交易日):"))
        self._minute_depth = QSpinBox()
        self._minute_depth.setRange(1, 30)
        self._minute_depth.setValue(22)
        depth_row.addWidget(self._minute_depth)
        depth_row.addStretch()
        ml.addLayout(depth_row)
        tip = QLabel("日线数据下载完成后自动执行（顺序：日线 → 分钟线 → 盘后预筛选）")
        tip.setStyleSheet(f"color: gray; font-size: {fs(11)}px;")
        tip.setWordWrap(True)
        ml.addWidget(tip)
        dgl.addWidget(minute_grp)

        gap_grp = FieldsetGroupBox("数据自愈")
        self._style_fieldset(gap_grp)
        sgl = gap_grp.layout()
        sgl.setSpacing(scaled_size(8))
        self._gap_chk = QCheckBox("数据缺口自动补偿")
        self._gap_chk.setChecked(True)
        sgl.addWidget(self._gap_chk)
        gap_tip = QLabel("收盘后数据未按时到位时，自动重试补日线、复权与指数，"
                         "并补跑盘后预筛选；仅在 15:35~次日 08:30 生效，"
                         "盘中不补历史数据")
        gap_tip.setStyleSheet(f"color: gray; font-size: {fs(11)}px;")
        gap_tip.setWordWrap(True)
        sgl.addWidget(gap_tip)
        dgl.addWidget(gap_grp)

        lay.addWidget(data_group)
        lay.addStretch()
        scroll.setWidget(inner)
        main_lay.addWidget(scroll, 1)

        # ── 底部按钮 ──
        btn_row = QHBoxLayout()
        btn_row.setSpacing(scaled_size(10))
        btn_row.addStretch()
        btn_save = QPushButton("保存")
        btn_save.setMinimumSize(scaled_size(96), scaled_size(38))
        btn_save.clicked.connect(self._on_save)
        btn_row.addWidget(btn_save)
        btn_cancel = QPushButton("取消")
        btn_cancel.setMinimumSize(scaled_size(96), scaled_size(38))
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)
        main_lay.addLayout(btn_row)

    def _build_task_card(self, task: dict) -> FieldsetGroupBox:
        tid = task["id"]
        grp = FieldsetGroupBox(f"{task['icon']} {task['name']}")
        self._style_fieldset(grp)

        gl = grp.layout()
        gl.setSpacing(scaled_size(8))

        row = QHBoxLayout()
        row.setSpacing(scaled_size(8))
        chk = QCheckBox("启用")
        chk.setChecked(True)
        row.addWidget(chk)
        row.addStretch()

        time_edit = QTimeEdit()
        disable_selector_wheel(time_edit)
        time_edit.setDisplayFormat("HH:mm")
        time_edit.setMinimumWidth(scaled_size(80))
        row.addWidget(QLabel("时间:"))
        row.addWidget(time_edit)

        btn = QPushButton("立即执行")
        btn.setMinimumWidth(scaled_size(80))
        btn.clicked.connect(lambda checked, t=tid: self._on_run_now(t))
        row.addWidget(btn)

        if tid == "post_market":
            btn_view = QPushButton("查看")
            btn_view.setMinimumWidth(scaled_size(56))
            btn_view.clicked.connect(self._on_view_results)
            row.addWidget(btn_view)
            self._post_push_chk = QCheckBox("盘后生成每日推送（仅归档，不发通知）")
            self._post_push_chk.setChecked(True)
            gl.addWidget(self._post_push_chk)

        gl.addLayout(row)

        status_lbl = QLabel("状态: 等待中")
        status_lbl.setStyleSheet(f"color: gray; font-size: {fs(13)}px;")
        gl.addWidget(status_lbl)

        # 盘中推送专属: 显示 Token 数量
        push_info = QLabel("")
        push_info.setStyleSheet(f"color: gray; font-size: {fs(11)}px;")
        if tid == "intraday":
            push_info.hide()
        gl.addWidget(push_info)

        self._task_widgets[tid] = {
            "chk": chk, "time": time_edit, "btn": btn,
            "status": status_lbl, "push_info": push_info,
        }
        return grp

    # ── 加载 ──
    def _load(self):
        self._chk_enabled.setChecked(
            self._s.value("arch/enabled", True, type=bool)
        )
        sn = self._s.value("strategy_name", "")
        idx = self._strat_combo.findText(sn)
        if idx >= 0:
            self._strat_combo.setCurrentIndex(idx)

        # 分钟线自动下载开关与深度（默认关、22）
        self._minute_chk.setChecked(
            self._s.value("task/minute_download/enabled", False, type=bool)
        )
        self._idle_boost_chk.setChecked(
            self._s.value("task/minute_download/idle_boost", True, type=bool)
        )
        self._minute_depth.setValue(
            self._s.value("task/minute_download/depth", 22, type=int)
        )
        raw_periods = str(self._s.value("task/minute_download/periods", "1,15") or "1,15")
        parts = {p.strip() for p in raw_periods.replace("，", ",").split(",") if p.strip()}
        self._minute_cb_1.setChecked("1" in parts)
        self._minute_cb_15.setChecked("15" in parts)
        if not (self._minute_cb_1.isChecked() or self._minute_cb_15.isChecked()):
            self._minute_cb_1.setChecked(True)

        # 数据缺口自动补偿（默认开）
        self._gap_chk.setChecked(
            self._s.value("task/data_gap/enabled", True, type=bool)
        )
        if hasattr(self, "_post_push_chk"):
            self._post_push_chk.setChecked(
                self._s.value("task/post_market/archive_daily_push", True, type=bool))

        # 各任务设置
        defaults = {
            "intraday":    (9, 45),
            "data_sync":   (15, 30),
            "post_market": (15, 35),
        }
        for tid, w in self._task_widgets.items():
            dh, dm = defaults.get(tid, (15, 0))
            h = self._s.value(f"task/{tid}/hour", dh, type=int)
            m = self._s.value(f"task/{tid}/minute", dm, type=int)
            w["time"].setTime(QTime(h, m))
            w["chk"].setChecked(
                self._s.value(f"task/{tid}/enabled", True, type=bool)
            )

        # 推送 token 数量（盘中任务显示）
        if "intraday" in self._task_widgets:
            raw = self._s.value("pushplus_tokens", "")
            tokens = []
            if raw:
                try:
                    import json
                    tokens = json.loads(raw)
                except Exception:
                    pass
            count = len([t for t in tokens if t.get("token")])
            info = f"推送渠道: {count} 个" if count > 0 else "推送渠道: 未配置"
            self._task_widgets["intraday"]["push_info"].setText(info)
            self._task_widgets["intraday"]["push_info"].show()

        self._refresh_status()


        # 加载预筛选策略
        import json as _j_pre
        raw_pre = self._s.value("task/pre_screen_strategies", "")
        pre_strategies = []
        if raw_pre:
            try:
                pre_strategies = _j_pre.loads(raw_pre)
            except Exception:
                pass
        for ps_name in pre_strategies:
            self._on_add_pre_row()
            if self._pre_rows:
                row = self._pre_rows[-1]
                idx = row["strategy"].findText(ps_name)
                if idx >= 0:
                    row["strategy"].setCurrentIndex(idx)

        # 加载策略推送调度
        import json as _j2
        raw_push = self._s.value("task/push_schedule", "")
        push_schedule = []
        if raw_push:
            try:
                push_schedule = _j2.loads(raw_push)
            except Exception:
                pass
        for ps in push_schedule:
            self._on_add_push_row()
            if self._push_rows:
                row = self._push_rows[-1]
                idx = row["strategy"].findText(ps.get("strategy", ""))
                if idx >= 0:
                    row["strategy"].setCurrentIndex(idx)
                row["time"].setTime(QTime(ps.get("hour", 14), ps.get("minute", 30)))
                row["chk"].setChecked(ps.get("enabled", True))
    def _refresh_status(self):
        """刷新各任务状态显示。"""
        st = self._mw.scheduler.task_status if self._mw.scheduler else {}
        for tid, w in self._task_widgets.items():
            ts = st.get(tid, {})
            last = ts.get("last_run", "")
            status = ts.get("status", "")
            count = ts.get("count", 0)
            error = ts.get("error", "")
            if status == "running":
                w["status"].setText("状态: ● 运行中")
                w["status"].setStyleSheet(f"color: #58a6ff; font-size: {fs(14)}px;")
            elif status == "success":
                text = f"状态: ✓ 完成 ({count} 只)"
                if last:
                    text += f"  {last[-8:]}"
                w["status"].setText(text)
                w["status"].setStyleSheet(f"color: #3fb950; font-size: {fs(14)}px;")
            elif status == "failed":
                w["status"].setText(f"状态: ✗ 失败 - {error}")
                w["status"].setStyleSheet(f"color: #f85149; font-size: {fs(14)}px;")
            else:
                w["status"].setText("状态: 等待中")
                w["status"].setStyleSheet(f"color: gray; font-size: {fs(14)}px;")

    # ── 手动执行 ──
    def _on_run_now(self, task_id: str):
        # 盘后预筛选：先检查数据新鲜度
        if task_id == "post_market":
            if not self._check_data_before_prefilter():
                return  # 用户取消

        fn_map = {
            "intraday":    self._mw.scheduler.run_intraday_now,
            "data_sync":   self._mw.scheduler.run_data_sync_now,
            "post_market": lambda: self._mw.scheduler.run_post_market_now(force=True),
        }
        fn = fn_map.get(task_id)
        if fn is None:
            return

        self._mw._log(f"[手动] 触发 {task_id}...")
        worker = SchedWorker(task_id, fn)
        worker.sig_log.connect(self._mw._log)
        worker.sig_done.connect(lambda tid: self._refresh_status())
        if not self._start_worker(worker, task_id):
            return

        # 立即更新状态为 running
        if task_id in self._task_widgets:
            self._task_widgets[task_id]["status"].setText("状态: ● 运行中")
            self._task_widgets[task_id]["status"].setStyleSheet(
                f"color: #58a6ff; font-size: {fs(14)}px;"
            )


    def _check_data_before_prefilter(self) -> bool:
        """预筛选前检查数据新鲜度，缺失时弹窗提醒。

        Returns:
            True: 可以继续执行预筛选
            False: 用户取消
        """
        sched = self._mw.scheduler
        if sched is None:
            return True  # 无数据同步引擎，直接跑

        freshness = sched.check_data_freshness()

        if freshness["syncing"]:
            QMessageBox.information(
                self, "数据下载中",
                "数据正在后台下载中，请稍候再试。"
            )
            return False

        if freshness["is_fresh"]:
            return True  # 数据已最新，直接跑

        # 数据缺失，弹窗确认
        missing = freshness["missing"]
        local_d = freshness["local_date"]
        target_d = freshness["target_date"]
        msg = (
            f"数据缺失 {missing} 天\n\n"
            f"本地最新: {local_d}\n"
            f"应更新至: {target_d}\n\n"
            f"建议先下载数据再进行预筛选。"
        )
        reply = QMessageBox.question(
            self, "数据未更新", msg,
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes
        )
        if reply == QMessageBox.Yes:
            # 下载并筛选
            self._mw._log("[手动] 先下载数据再预筛选...")
            self._do_download_then_prefilter()
            return False  # 已启动下载链，不继续当前操作
        elif reply == QMessageBox.No:
            # 仅筛选（用旧数据）
            self._mw._log("[手动] 用户选择仅筛选（数据可能不是最新）")
            return True
        else:
            # 取消
            return False


    def _on_view_results(self):
        """Show pre-screen results grouped by strategy."""
        import json, os as _os
        root = _os.path.dirname(self._mw._tdx_path)
        strategies_dir = _os.path.join(root, "strategies")
        if not _os.path.isdir(strategies_dir):
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.information(self, "Pre-screen", "No data")
            return

        groups = {}
        total = 0
        for sname in _os.listdir(strategies_dir):
            sdir = _os.path.join(strategies_dir, sname)
            if not _os.path.isdir(sdir) or sname.startswith("_"):
                continue
            wl_path = _os.path.join(sdir, "watchlist.json")
            if not _os.path.exists(wl_path):
                continue
            try:
                with open(wl_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                stocks = data.get("stocks", [])
                if stocks:
                    groups[sname] = stocks
                    total += len(stocks)
            except Exception:
                pass

        if not groups:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.information(self, "Pre-screen", "No data, run pre-screen first")
            return

        lines = []
        lines.append(f"Total: {total} stocks, {len(groups)} strategies")
        lines.append("")
        for sname, stocks in groups.items():
            lines.append(f"[{sname}]")
            for i, s in enumerate(stocks, 1):
                cd = s.get("code", "")
                nm = s.get("name", "")
                tag = s.get("tag", "")
                mk = s.get("market", "")
                if "主板" in mk: mk_s = "主"
                elif "创业" in mk: mk_s = "创"
                elif "科创" in mk: mk_s = "科"
                else: mk_s = mk[:1] if mk else ""
                tag_s = f" {tag}" if tag else ""
                lines.append(f"  {i}. {nm} {cd} [{mk_s}]{tag_s}")
            lines.append("")

        dlg = QDialog(self)
        dlg.setWindowTitle("Pre-screen Results")
        dlg.resize(450, 520)
        from PyQt5.QtWidgets import QTextEdit, QVBoxLayout, QPushButton
        lay = QVBoxLayout(dlg)
        te = QTextEdit()
        te.setReadOnly(True)
        te.setStyleSheet(f"background: #0d1117; color: #c9d1d9; font-family: Microsoft YaHei; font-size: {fs(14)}px;")
        te.setPlainText(chr(10).join(lines))
        lay.addWidget(te)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(dlg.accept)
        lay.addWidget(btn_close)
        dlg.exec_()
    def _do_download_then_prefilter(self):
        """先下载数据，下载成功后自动预筛选。"""
        sched = self._mw.scheduler

        def dl_and_screen():
            sched.run_data_sync_now()
            # 下载后检查结果
            status = sched.task_status.get("data_sync", {})
            if status.get("status") == "success":
                self._mw._log("[手动] 下载完成，开始预筛选...")
                sched.run_post_market_now(force=True)
            else:
                self._mw._log("[手动] 下载失败，跳过预筛选")
            self._refresh_status()

        worker = SchedWorker("download_screen", dl_and_screen)
        worker.sig_log.connect(self._mw._log)
        worker.sig_done.connect(lambda tid: self._refresh_status())
        if not self._start_worker(worker, "download_screen"):
            return

        if "post_market" in self._task_widgets:
            self._task_widgets["post_market"]["status"].setText("状态: ● 下载中...")
            self._task_widgets["post_market"]["status"].setStyleSheet(
                f"color: #58a6ff; font-size: {fs(14)}px;"
            )

    # ── 保存 ──

    # ── 策略推送行管理 ──


    # ── 策略预筛选行管理 ──

    def _on_add_pre_row(self):
        """添加一条预筛选策略行。"""
        strategies = list(self._mw._strategies.keys())
        if not strategies:
            return

        row = QHBoxLayout()
        row.setSpacing(scaled_size(8))
        row.addWidget(QLabel("策略:"))

        strat_combo = QComboBox()
        strat_combo.addItems(strategies)
        disable_selector_wheel(strat_combo)
        strat_combo.setMinimumWidth(scaled_size(180))
        row.addWidget(strat_combo, 1)

        btn_del = QPushButton("删除")
        btn_del.setFixedWidth(scaled_size(56))
        row.addWidget(btn_del)

        row_data = {"strategy": strat_combo}
        self._pre_rows.append(row_data)

        # 插入到添加按钮之前
        idx = self._pre_layout.count() - 1  # before add button row
        if idx < 0:
            idx = 0
        self._pre_layout.insertLayout(idx, row)

        btn_del.clicked.connect(lambda: self._on_del_pre_row(row, row_data))

    def _on_del_pre_row(self, row_layout, row_data):
        """删除一条预筛选策略行。"""
        if row_data in self._pre_rows:
            self._pre_rows.remove(row_data)
        while row_layout.count():
            item = row_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._pre_layout.removeItem(row_layout)
    def _on_push_now(self):
        """立即执行一次当前配置的策略推送，复用托盘「立即推送」逻辑。"""
        mw = self._mw
        if hasattr(mw, "_tray_run_push_now"):
            mw._tray_run_push_now()

    def _on_add_push_row(self):
        """添加一条策略推送行。"""
        strategies = list(self._mw._strategies.keys())
        if not strategies:
            return

        row = QHBoxLayout()
        row.setSpacing(scaled_size(8))

        chk = QCheckBox("启用")
        chk.setChecked(True)
        row.addWidget(chk)

        strat_combo = QComboBox()
        strat_combo.addItems(strategies)
        disable_selector_wheel(strat_combo)
        strat_combo.setMinimumWidth(scaled_size(180))
        row.addWidget(strat_combo)

        row.addWidget(QLabel("时间:"))

        time_edit = QTimeEdit()
        disable_selector_wheel(time_edit)
        time_edit.setDisplayFormat("HH:mm")
        time_edit.setMinimumWidth(scaled_size(80))
        time_edit.setTime(QTime(14, 30))
        row.addWidget(time_edit)

        btn_del = QPushButton("删除")
        btn_del.setFixedWidth(scaled_size(56))
        row.addWidget(btn_del)

        row_data = {"strategy": strat_combo, "time": time_edit, "chk": chk}
        self._push_rows.append(row_data)

        # 插入到添加按钮之前
        idx = self._push_layout.count() - 2  # before add button row + token label
        if idx < 0:
            idx = 0
        self._push_layout.insertLayout(idx, row)

        btn_del.clicked.connect(lambda: self._on_del_push_row(row, row_data))

    def _on_del_push_row(self, row_layout, row_data):
        """删除一条策略推送行。"""
        if row_data in self._push_rows:
            self._push_rows.remove(row_data)
        # 清除 layout 中的所有 widget
        while row_layout.count():
            item = row_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        # 从父 layout 中移除
        self._push_layout.removeItem(row_layout)
    def _on_save(self):
        self._s.setValue("arch/enabled", self._chk_enabled.isChecked())
        self._s.setValue("task/minute_download/enabled", self._minute_chk.isChecked())
        self._s.setValue("task/minute_download/idle_boost", self._idle_boost_chk.isChecked())
        self._s.setValue("task/minute_download/depth", self._minute_depth.value())
        chosen = [str(p) for p, cb in ((1, self._minute_cb_1), (15, self._minute_cb_15))
                  if cb.isChecked()]
        if self._minute_chk.isChecked() and not chosen:
            QMessageBox.warning(self, "提示",
                                "至少需要勾选一个下载周期（1分钟 / 15分钟）。")
            return
        self._s.setValue("task/minute_download/periods", ",".join(chosen or ["1"]))
        self._s.setValue("task/data_gap/enabled", self._gap_chk.isChecked())
        if hasattr(self, "_post_push_chk"):
            self._s.setValue("task/post_market/archive_daily_push",
                             self._post_push_chk.isChecked())
        self._s.setValue("strategy_name", self._strat_combo.currentText())

        # 保存固定任务时间
        for tid, w in self._task_widgets.items():
            t = w["time"].time()
            self._s.setValue(f"task/{tid}/hour", t.hour())
            self._s.setValue(f"task/{tid}/minute", t.minute())
            self._s.setValue(f"task/{tid}/enabled", w["chk"].isChecked())

        # 保存预筛选策略
        pre_strategies = [row["strategy"].currentText() for row in self._pre_rows]
        import json as _j_pre2
        self._s.setValue("task/pre_screen_strategies", _j_pre2.dumps(pre_strategies, ensure_ascii=False))

        # 保存策略推送调度
        push_schedule = []
        for row in self._push_rows:
            t = row["time"].time()
            push_schedule.append({
                "strategy": row["strategy"].currentText(),
                "hour": t.hour(),
                "minute": t.minute(),
                "enabled": row["chk"].isChecked(),
            })
        import json as _j3
        self._s.setValue("task/push_schedule", _j3.dumps(push_schedule, ensure_ascii=False))

        # 重建 scheduler
        name = self._strat_combo.currentText()
        if name in self._mw._strategies:
            self._mw._current_strategy = self._mw._strategies[name]
            self._mw._settings.setValue("strategy_name", name)
        self._mw._init_scheduler()
        self._mw._log("任务配置已保存")
        self.accept()
