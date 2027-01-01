# -*- coding: utf-8 -*-
import os, struct, threading
from datetime import datetime, timedelta
dt_mod = datetime  # alias for DataDialog, timedelta

from PyQt5.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTextEdit, QGroupBox, QProgressBar, QLineEdit,
    QScrollArea, QDateEdit, QFileDialog, QMessageBox,
    QCheckBox, QComboBox, QFrame
)
from PyQt5.QtCore import QDate, QSettings, pyqtSignal
from ui.utils import scaled_size, fs, disable_scroll_on_selectors, progress_log_line
from ui.settings_schema import get_setting
from ui.safe_worker import SafeWorker
from ui.fieldset import FieldsetGroupBox
from ui.theme import _tokens as theme_tokens
from engine.downloader import DownloadWorker, source_order_for
from engine.minute_process_worker import MinuteDownloadProcessWorker as MinuteDownloadWorker
from engine.data_integrity import IntegrityWorker, IntegrityEngine, RepairWorker
from engine.scheduler import minute_periods_setting

# 节假日校准的「不采用」原因文案（domain.calendar.holiday_status()["last_check"].reason）。
# 以前失败一律写“数据源不可用”，把「官方还没公布次年安排」这种正常情况也报成故障
# （2027 年就是这种），所以按原因分开说。
# 目录计数缓存：只按目录 mtime_ns 失效；数据窗口打开时不再同步 os.listdir 几千个文件（先缓解卡顿）
# 只用于概览的只数展示，不参与任何数据日期/下载决策。
_DIR_COUNT_CACHE = {}


def _cached_file_count(dirpath, suffix):
    try:
        sig = os.stat(dirpath).st_mtime_ns
    except OSError:
        return 0
    key = (dirpath, suffix)
    rec = _DIR_COUNT_CACHE.get(key)
    if rec is not None and rec[0] == sig:
        return rec[1]
    try:
        n = sum(1 for fn in os.listdir(dirpath) if fn.endswith(suffix))
    except OSError:
        return 0
    _DIR_COUNT_CACHE[key] = (sig, n)
    return n


_HOLIDAY_REASON_TEXT = {
    "unpublished": "官方安排尚未发布（沿用预估日历）",
    "incomplete": "数据不完整（本轮不采用）",
    "error": "数据源不可用（次日重试）",
    "fresh": "已在复核期内",
    "ok": "已更新",
}

def _format_minute_finished(result):
    """后台分钟线下载完成结果→一行日志文本。"""
    result = result or {}
    if result.get("mode") == "skip":
        return "[分钟] 本地分钟线已覆盖最近窗口，无需下载"
    parts = []
    for period, st in result.get("periods", {}).items():
        cov = st.get("coverage") or {}
        parts.append(
            f"{period}分: 成功 {st['success']} 跳过 {st['skipped']} 失败 {st['failed']} 无数据 {st['no_data']}"
            f" | 覆盖 {cov.get('min_date', '?')} ~ {cov.get('max_date', '?')}")
    if parts:
        text = "[分钟] 下载完成: " + "; ".join(parts)
    else:
        text = "[分钟] 下载未开始或无结果"
    if result.get("error"):
        text += f" | 异常: {result['error']}"
    return text




def _format_dedupe_finished(result):
    """后台去重完成结果→一行日志文本。"""
    result = result or {}
    if result.get("error"):
        return "[数据] 清理重复数据失败: %s" % result["error"]
    return (
        "[数据] 清理重复数据完成: 扫描 %d | 重写 %d | 清除重复 %d | 错误 %d"
        % (result.get("scanned", 0), result.get("rewritten", 0),
           result.get("duplicates_removed", 0), result.get("errors", 0))
    )


class _ForwardingLog(QTextEdit):
    """数据面板日志控件，仅转发到主窗口日志区。"""

    def __init__(self, owner, prefix, parent=None):
        super().__init__(parent)
        self._owner = owner
        self._prefix = prefix

    def append(self, msg):
        if msg and str(msg).strip():
            self._owner._forward_log(self._prefix, str(msg))

    def append_prefix(self, prefix, msg):
        if msg and str(msg).strip():
            self._owner._forward_log(prefix, str(msg))

    def clear(self):
        pass


class _DedupeWorker(SafeWorker):
    """后台执行本地数据去重，供数据维护页手动触发。"""

    sig_log = pyqtSignal(str)
    sig_finished = pyqtSignal(dict)

    def __init__(self, data_dir):
        super().__init__()
        self.data_dir = data_dir

    def _run(self):
        from engine.data_cleaner import clean_duplicates
        self.sig_log.emit("开始清理本地重复数据...")
        try:
            result = clean_duplicates(self.data_dir, dry_run=False)
        except Exception as exc:
            result = {
                "scanned": 0,
                "rewritten": 0,
                "errors": 1,
                "duplicates_removed": 0,
                "error": str(exc),
            }
        self.sig_finished.emit(result)







class _AdjustFactorWorker(SafeWorker):
    """后台重新缓存复权因子。"""
    sig_log = pyqtSignal(str)
    sig_progress = pyqtSignal(int, int)
    sig_finished = pyqtSignal(dict)

    def __init__(self, data_dir):
        super().__init__()
        self.data_dir = data_dir

    def _run(self):
        from engine.downloader import DownloadEngine, try_acquire_download, release_download
        if not try_acquire_download():
            self.sig_log.emit("[复权因子] 已有下载任务在运行，本次跳过")
            self.sig_finished.emit({
                "total": 0, "downloaded": 0, "skipped": 0, "failed": 0,
                "error": "download_active",
            })
            return
        try:
            self.sig_log.emit("[复权因子] 开始缓存...")
            eng = DownloadEngine(
                self.data_dir,
                on_log=lambda m: self.sig_log.emit(m),
                on_progress=lambda c, t: self.sig_progress.emit(c, t),
            )
            result = eng.precache_adjust_factors()
        except Exception as exc:
            result = {
                "total": 0, "downloaded": 0, "skipped": 0, "failed": 0,
                "error": str(exc),
            }
        finally:
            release_download()
        self.sig_finished.emit(result)


class _HolidayWorker(SafeWorker):
    """后台校准节假日。"""
    sig_log = pyqtSignal(str)
    sig_finished = pyqtSignal(dict)

    def __init__(self):
        super().__init__()

    def _run(self):
        try:
            from domain.calendar import calibrate_holidays, holiday_status
            self.sig_log.emit("[节假日校准] 开始校准...")
            result = calibrate_holidays()
            status = holiday_status()
            years = result.get("years", {})
            ok = [y for y, st in years.items() if st == "ok"]
            failed = [y for y, st in years.items() if st == "failed"]
            self.sig_finished.emit({
                "ok": ok,
                "failed": failed,
                "updated": status.get("updated", ""),
                "status": status,
            })
        except Exception as exc:
            self.sig_finished.emit({"ok": [], "failed": [], "error": str(exc)})


class _DailyIntegrityWorker(SafeWorker):
    """后台执行仅日线完整性检查。"""
    sig_progress = pyqtSignal(int, int)
    sig_log = pyqtSignal(str)
    sig_finished = pyqtSignal(object)

    def __init__(self, data_dir):
        super().__init__()
        self.data_dir = data_dir

    def _run(self):
        from engine.data_integrity import IntegrityEngine
        self.sig_log.emit("[日线] 正在检查日线完整性...")
        stop = threading.Event()
        eng = IntegrityEngine(
            self.data_dir,
            on_log=lambda m: self.sig_log.emit(m),
            on_progress=lambda c, t: self.sig_progress.emit(c, t),
            stop_event=stop)
        report = eng.check()
        self.sig_finished.emit(report)


class _MinuteIntegrityWorker(SafeWorker):
    """后台执行分钟线完整性检查。"""
    sig_progress = pyqtSignal(int, int)
    sig_log = pyqtSignal(str)
    sig_finished = pyqtSignal(dict)

    def __init__(self, data_dir, start_date, end_date, periods):
        super().__init__()
        self.data_dir = data_dir
        self.start_date = start_date
        self.end_date = end_date
        self.periods = periods

    def _run(self):
        from engine.data_integrity import IntegrityEngine
        self.sig_log.emit("[分钟] 正在检查分钟线完整性...")
        stop = threading.Event()
        eng = IntegrityEngine(
            self.data_dir,
            on_log=lambda m: self.sig_log.emit(m),
            on_progress=lambda c, t: self.sig_progress.emit(c, t),
            stop_event=stop)
        report = eng.check_minute(
            periods=self.periods, start_date=self.start_date,
            end_date=self.end_date, sample=200, deep_days=0)
        self.sig_finished.emit(report)


class _OverviewCard(FieldsetGroupBox):
    """总览卡片：自绘字段集标题嵌线 + 状态灯 + 状态文本/操作按钮。"""
    def __init__(self, title, button_text="", callback=None, parent=None, palette=None):
        super().__init__(title)
        p = palette or theme_tokens.data_dialog_palette(True)
        self._palette = p
        self.set_border_color(p['card_border'])
        self.set_title_color(p['text'])
        self.set_background_color(p['window'])
        self.set_content_font_size(fs(theme_tokens.FONT["base"]))

        root = self.layout()
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(scaled_size(8))
        self.set_title_font_size(fs(theme_tokens.FONT["title"]))
        self.set_marker("●", p["warn"])

        self._body = QVBoxLayout()
        self._body.setContentsMargins(0, scaled_size(6), 0, 0)
        self._body.setSpacing(scaled_size(6))
        root.addLayout(self._body)

        self._status_lbl = QLabel("--")
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setStyleSheet(
            f"color: {p['muted']}; font-size: {fs(theme_tokens.FONT['sm'])}px;")
        self._btn = None
        if button_text:
            row = QHBoxLayout()
            row.setSpacing(scaled_size(8))
            row.addWidget(self._status_lbl, 1)
            self._btn = QPushButton(button_text)
            self._btn.setMinimumHeight(scaled_size(34))
            self._btn.setStyleSheet(
                f"QPushButton {{ background: {p['btn_bg']}; color: {p['text']}; "
                f"border: 1px solid {p['card_border']}; "
                f"border-radius: {theme_tokens.RADIUS}px; padding: 0 14px; "
                f"font-size: {fs(theme_tokens.FONT['base'])}px; }}"
                f"QPushButton:hover {{ background: {p['btn_hover']}; }}"
                f"QPushButton:disabled {{ background: {p['panel']}; color: {p['muted']}; "
                f"border: 1px solid {p['disabled_border']}; }}")
            if callback is not None:
                self._btn.clicked.connect(callback)
            row.addWidget(self._btn)
            self._body.addLayout(row)
        else:
            self._body.addWidget(self._status_lbl)

    def set_light(self, state):
        colors = {"green": self._palette["success"], "yellow": self._palette["warn"],
                  "red": self._palette["danger"]}
        color = colors.get(state, self._palette["muted"])
        self.set_marker("●", color)

    def set_status_text(self, text):
        self._status_lbl.setText(text)

    def status_label(self):
        return self._status_lbl

    def button(self):
        return self._btn

    def body_layout(self):
        return self._body


class DataDialog(QDialog):
    # 概览目录统计在后台线程算完 → 回主线程（只更新展示，不参与日期/下载决策）
    _sig_overview_counts = pyqtSignal(str, object, object)

    def __init__(self, main_window, parent=None, on_log=None):
        super().__init__(parent or main_window)
        self._mw = main_window
        self._s = main_window._settings
        self._worker = None
        self._dedupe_worker = None
        self._on_log = on_log  # callback for forwarding to main window log
        # 区间补历史：日期框被用户显式设置过（或存在区间记忆）时，一键维护按区间补
        # 日线/分钟线各记各的 dirty，两侧区间互相独立
        self._range_dirty_daily = False
        self._range_dirty_minute = False
        self._setting_dates = False
        self._palette = self._theme_colors()
        self.setWindowTitle(chr(25968) + chr(25454) + chr(32500) + chr(25252))
        self.resize(760, 980)
        self.setMinimumSize(680, 560)
        saved_w = self._s.value("ui/data_dialog/width", 760, type=int)
        saved_h = self._s.value("ui/data_dialog/height", 980, type=int)
        self.resize(max(saved_w, self.minimumWidth()), max(saved_h, self.minimumHeight()))
        self._init_ui()
        self._init_range_controls()
        disable_scroll_on_selectors(self)
        self._overview_counts = None
        self._overview_counts_loading = False
        self._overview_latest = ""
        self._overview_today = ""
        self._sig_overview_counts.connect(self._on_overview_counts_ready)
        self._auto_detect()
        self._adopt_running_downloaders_for_stop()

    # _minute_worker 兼容属性 → 主窗口 _minute_jobs["bulk"] 唯一登记处。
    # 关闭数据窗口不再把 worker 从本窗口“转移”到主窗口（两边各自存一份）；
    # 始终是同一份登记，重新打开时 attach 的也是它。
    @property
    def _minute_worker(self):
        mw = getattr(self, "_mw", None)
        getter = getattr(mw, "minute_job", None)
        if callable(getter):
            return getter("bulk")
        return getattr(self, "_local_minute_worker", None)

    @_minute_worker.setter
    def _minute_worker(self, w):
        mw = getattr(self, "_mw", None)
        put = getattr(mw, "_minute_job_set", None)
        if callable(put):
            put("bulk", w)
        else:
            self._local_minute_worker = w

    def _reattach_worker(self, w, start_btn, stop_btn, handlers):
        """把已在主窗口共享登记里的运行中 worker 重新接到本窗口的按钮/槽。"""
        getattr(self, start_btn).setEnabled(False)
        getattr(self, stop_btn).setEnabled(True)
        for sig_name, handler_name in zip(("sig_progress", "sig_log", "sig_finished"), handlers):
            sig = getattr(w, sig_name, None)
            handler = getattr(self, handler_name, None)
            if sig is None or handler is None:
                continue
            try:
                sig.disconnect(handler)
            except Exception:
                pass
            try:
                sig.connect(handler)
            except Exception:
                pass

    def _adopt_running_downloaders_for_stop(self):
        """重新打开数据窗口：只把主窗口已持有 worker 的信号重新接到本窗口（不复制所有权）。"""
        mw = self._mw
        d = getattr(mw, "_bg_downloader", None)
        if d is not None and callable(getattr(d, "isRunning", None)) and d.isRunning():
            self._worker = d
            self._reattach_worker(d, "_dl_btn", "_stop_btn",
                                  ("_on_dl_progress", "_on_dl_log", "_on_dl_finished"))
        # 分钟 worker 唯一登记在主窗口 _minute_jobs["bulk"]；本窗口的 _minute_worker
        # 只是指向它的兼容属性，不再写回、不再复制一份。
        w = mw.minute_job("bulk") if callable(getattr(mw, "minute_job", None)) else None
        if w is None:
            w = getattr(mw, "_bg_minute_downloader", None)
        if w is not None and callable(getattr(w, "isRunning", None)) and w.isRunning():
            self._reattach_worker(w, "_minute_btn", "_minute_stop_btn",
                                  ("_on_minute_progress", "_on_minute_log", "_on_minute_finished"))
            sc = getattr(w, "sig_chunk", None)
            if sc is not None:
                try:
                    sc.disconnect(self._on_minute_chunk)
                except Exception:
                    pass
                try:
                    sc.connect(self._on_minute_chunk)
                except Exception:
                    pass

    def _save_size(self):
        self._s.setValue("ui/data_dialog/width", max(self.width(), self.minimumWidth()))
        self._s.setValue("ui/data_dialog/height", max(self.height(), self.minimumHeight()))

    def _theme_colors(self):
        """与主界面主题保持一致的颜色变量（唯一来源：ui.theme._tokens）。"""
        dark = str(get_setting(self._s, "theme")) == "深色"
        return theme_tokens.data_dialog_palette(dark)

    def _base_qss(self):
        p = self._palette
        return (
            f"QDialog {{ background: {p['window']}; }}"
            f"QLabel {{ color: {p['text']}; }}"
            f"QLineEdit, QDateEdit, QComboBox {{ color: {p['text']}; "
            f"background: {p['input']}; border: 1px solid {p['card_border']}; "
            f"border-radius: {theme_tokens.RADIUS}px; padding: 0 6px; }}"
            f"QCheckBox {{ color: {p['text']}; }}"
            f"QGroupBox {{ color: {p['text']}; }}"
            f"QPushButton {{ background: {p['btn_bg']}; color: {p['btn_text']}; "
            f"border: 1px solid {p['card_border']}; "
            f"border-radius: {theme_tokens.RADIUS}px; padding: 0 10px; }}"
            f"QPushButton:hover {{ background: {p['btn_hover']}; }}"
            f"QPushButton:disabled {{ background: {p['panel']}; color: {p['muted']}; "
            f"border: 1px solid {p['disabled_border']}; }}"
        )

    def _secondary_btn_qss(self):
        p = self._palette
        return (
            f"QPushButton {{ background: {p['btn_bg']}; color: {p['btn_text']}; "
            f"border: 1px solid {p['card_border']}; "
            f"border-radius: {theme_tokens.RADIUS}px; padding: 0 10px; "
            f"font-size: {fs(theme_tokens.FONT['base'])}px; }}"
            f"QPushButton:hover {{ background: {p['btn_hover']}; }}"
            f"QPushButton:disabled {{ background: {p['panel']}; color: {p['muted']}; "
            f"border: 1px solid {p['disabled_border']}; }}"
        )

    def _primary_btn_qss(self):
        p = self._palette
        return (
            f"QPushButton {{ background: {p['primary']}; color: {p['on_primary']}; "
            f"border: 1px solid {p['primary_hover']}; "
            f"border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 18px; font-size: {fs(theme_tokens.FONT['base'])}px; font-weight: bold; }}"
            f"QPushButton:hover {{ background: {p['primary_hover']}; }}"
            f"QPushButton:disabled {{ background: {p['btn_bg']}; color: {p['muted']}; "
            f"border: 1px solid {p['disabled_border']}; }}"
        )

    def _log_qss(self):
        p = self._palette
        return (
            f"QTextEdit {{ background: {p['panel']}; color: {p['text']}; "
            f"border: 1px solid {p['card_border']}; font-family: Consolas; font-size: {fs(12)}px; }}"
        )

    def _forward_log(self, prefix, msg):
        """Forward logs to the main window bottom-right area."""
        text = f"{prefix}{msg}"
        if self._on_log:
            self._on_log(text)
        elif hasattr(self._mw, "_log"):
            self._mw._log(text)

    def _init_ui(self):

        main_lay = QVBoxLayout(self)
        main_lay.setContentsMargins(14, 14, 14, 14)
        main_lay.setSpacing(scaled_size(theme_tokens.SPACE["lg"]))

        dir_grp = FieldsetGroupBox(chr(25968) + chr(25454) + chr(23384) + chr(20648) + chr(20301) + chr(32622))
        dir_grp.set_border_color(self._palette["card_border"])
        dir_grp.set_title_color(self._palette["text"])
        dir_grp.set_background_color(self._palette["window"])
        dir_grp.set_title_font_size(fs(13))
        dir_grp.set_content_font_size(fs(12))
        dg = QHBoxLayout()
        dg.setSpacing(scaled_size(8))
        dir_grp.layout().addLayout(dg)
        self._dir_edit = QLineEdit()
        self._dir_edit.setReadOnly(True)
        self._dir_edit.setMinimumHeight(scaled_size(32))
        dg.addWidget(self._dir_edit, 1)
        browse_btn = QPushButton(chr(27983) + chr(35272))
        browse_btn.setMinimumSize(scaled_size(96), scaled_size(34))
        browse_btn.setStyleSheet(self._secondary_btn_qss())
        browse_btn.clicked.connect(self._browse_dir)
        dg.addWidget(browse_btn)
        main_lay.addWidget(dir_grp)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._scroll_body = QWidget()
        self._scroll_body.setStyleSheet(
            f"background: {self._palette['window']};")
        body_lay = QVBoxLayout(self._scroll_body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(scaled_size(theme_tokens.SPACE["lg"]))
        self._build_overview_tab(body_lay)
        self._scroll.setWidget(self._scroll_body)
        main_lay.addWidget(self._scroll, 1)

        self.setStyleSheet(self._base_qss())

    def _browse_dir(self):
        p = QFileDialog.getExistingDirectory(self, chr(36873) + chr(25321) + chr(25968) + chr(25454) + chr(30446) + chr(24405),
            self._dir_edit.text() or os.path.expanduser('~'))
        if p:
            self._dir_edit.setText(p)
            self._s.setValue('data_storage/work_dir', p)
            self._auto_detect()

    def _build_overview_tab(self, lay):
        data_row = QHBoxLayout()
        data_row.setSpacing(scaled_size(theme_tokens.SPACE["lg"]))

        self._daily_card = _OverviewCard("日线数据", palette=self._palette)
        self._ov_local_lbl = self._daily_card.status_label()
        daily_body = self._daily_card.body_layout()
        daily_body.setSpacing(scaled_size(8))
        self._build_daily_column(daily_body)
        data_row.addWidget(self._daily_card, 1)

        self._minute_card = _OverviewCard("分钟线", palette=self._palette)
        self._ov_minute_lbl = self._minute_card.status_label()
        self._ov_minute_lbl.setText("未检查")
        minute_body = self._minute_card.body_layout()
        minute_body.setSpacing(scaled_size(8))
        self._build_minute_column(minute_body)
        data_row.addWidget(self._minute_card, 1)
        lay.addLayout(data_row)

        maint_row1 = QHBoxLayout()
        maint_row1.setSpacing(scaled_size(theme_tokens.SPACE["lg"]))
        self._factor_card = _OverviewCard(
            "复权因子", "重新缓存", self._start_factor_cache, palette=self._palette)
        self._ov_factor_lbl = self._factor_card.status_label()
        self._factor_btn = self._factor_card.button()
        maint_row1.addWidget(self._factor_card, 1)
        self._holiday_card = _OverviewCard(
            "节假日校准", "立即校准", self._start_holiday_calibrate, palette=self._palette)
        self._ov_holiday_lbl = self._holiday_card.status_label()
        self._holiday_btn = self._holiday_card.button()
        maint_row1.addWidget(self._holiday_card, 1)
        lay.addLayout(maint_row1)

        maint_row2 = QHBoxLayout()
        maint_row2.setSpacing(scaled_size(theme_tokens.SPACE["lg"]))
        self._integrity_card = _OverviewCard(
            "数据完整性", "检查", self._start_full_integrity_check, palette=self._palette)
        self._ov_audit_lbl = self._integrity_card.status_label()
        self._ov_audit_lbl.setText("未检查")
        self._ov_integrity_btn = self._integrity_card.button()
        maint_row2.addWidget(self._integrity_card, 1)

        self._dedupe_card = _OverviewCard(
            "重复数据", "清理重复数据", self._start_manual_dedupe, palette=self._palette)
        self._ov_dedupe_lbl = self._dedupe_card.status_label()
        self._ov_dedupe_lbl.setText("未检查")
        self._dedupe_btn = self._dedupe_card.button()
        maint_row2.addWidget(self._dedupe_card, 1)
        for card in (self._factor_card, self._holiday_card,
                     self._integrity_card, self._dedupe_card):
            card.setMinimumHeight(scaled_size(88))
        lay.addLayout(maint_row2)

        self._maintain_btn = QPushButton(
            "一键维护（日线 → 复权 → 指数 → 分钟线 → 审查/去重）")
        self._maintain_btn.setMinimumHeight(scaled_size(42))
        self._maintain_btn.setMinimumWidth(scaled_size(380))
        self._maintain_btn.setStyleSheet(self._primary_btn_qss())
        self._maintain_btn.clicked.connect(self._start_maintenance)
        self._maintain_btn_text = self._maintain_btn.text()
        # 区间模式才显示：清掉区间记忆并回到默认填充
        self._range_reset_btn = QPushButton("恢复默认")
        self._range_reset_btn.setMinimumHeight(scaled_size(42))
        self._range_reset_btn.setStyleSheet(self._secondary_btn_qss())
        self._range_reset_btn.clicked.connect(self._reset_range_mode)
        self._range_reset_btn.setVisible(False)
        btn_row = QHBoxLayout()
        btn_row.setSpacing(scaled_size(8))
        btn_row.addWidget(self._maintain_btn, 1)
        btn_row.addWidget(self._range_reset_btn)
        lay.addLayout(btn_row)

        self._ov_prog = QProgressBar()
        self._ov_prog.setVisible(False)
        self._ov_prog.setFormat("%v / %m")
        lay.addWidget(self._ov_prog)

        self._ov_status = QLabel("就绪")
        self._ov_status.setStyleSheet(
            f"color: {self._palette['muted']}; "
            f"font-size: {fs(theme_tokens.FONT['base'])}px;")
        lay.addWidget(self._ov_status)
        # 剩余高度交给空白，避免被最后一行标签吃掉（原先该标签被拉到 131px 高）
        lay.addStretch(1)

        self._sync_integrity_state()

    # ── 区间补历史（用户在日期框显式设置区间后，一键维护按区间补） ──

    _RANGE_MIN_DATE = "19910101"    # 与 engine/downloader.py 硬下限一致（休市日表覆盖起点）
    # 日线与分钟线区间各自独立记忆；旧版共用的 data/backfill/start_date|end_date 一次性迁移
    _RANGE_KEYS = {
        "daily": ("data/backfill/daily/start_date", "data/backfill/daily/end_date"),
        "minute": ("data/backfill/minute/start_date", "data/backfill/minute/end_date"),
    }
    _RANGE_LEGACY_KEYS = ("data/backfill/start_date", "data/backfill/end_date")

    def _init_range_controls(self):
        """日期框下限 + 区间 dirty 监听（程序回填不算用户编辑）。"""
        min_qdate = QDate(int(self._RANGE_MIN_DATE[:4]), int(self._RANGE_MIN_DATE[4:6]),
                          int(self._RANGE_MIN_DATE[6:]))
        for which, edits in (("daily", (self._start_edit, self._end_edit)),
                             ("minute", (self._minute_start_edit, self._minute_end_edit))):
            for edit in edits:
                edit.setMinimumDate(min_qdate)
                edit.dateChanged.connect(
                    lambda _d, w=which: self._on_range_date_changed(w))
        self._update_range_ui()

    def _range_mode_daily(self) -> bool:
        """日线是否进入区间模式：编辑过日线日期框，或存在日线区间记忆。"""
        return self._range_mode_of("daily")

    def _range_mode_minute(self) -> bool:
        """分钟线是否进入区间模式：编辑过分钟线日期框，或存在分钟线区间记忆。"""
        return self._range_mode_of("minute")

    def _range_mode(self) -> bool:
        """任一侧进入区间模式即为真（维护按钮文案与概览提示用）。"""
        return self._range_mode_daily() or self._range_mode_minute()

    def _range_mode_of(self, which: str) -> bool:
        if getattr(self, "_range_dirty_" + which, False):
            return True
        return bool(self._read_range_memory(which))

    def _daily_range(self):
        return (self._start_edit.date().toString("yyyyMMdd"),
                self._end_edit.date().toString("yyyyMMdd"))

    def _minute_range(self):
        return (self._minute_start_edit.date().toString("yyyyMMdd"),
                self._minute_end_edit.date().toString("yyyyMMdd"))

    @staticmethod
    def _fmt_date(value: str) -> str:
        v = str(value or "")
        return f"{v[:4]}-{v[4:6]}-{v[6:]}" if len(v) == 8 else (v or "?")

    def _range_summary(self) -> str:
        """日线区间显示串（进度条/日志沿用日线口径）。"""
        return self._range_summary_of("daily")

    def _range_summary_of(self, which: str) -> str:
        start, end = self._daily_range() if which == "daily" else self._minute_range()
        return f"{self._fmt_date(start)} ~ {self._fmt_date(end)}"

    def _range_problem(self, start: str, end: str) -> str:
        """区间校验：返回错误文案，空串表示通过（口径与引擎硬下限一致）。"""
        if (len(str(start)) != 8 or len(str(end)) != 8
                or not str(start).isdigit() or not str(end).isdigit()):
            return "日期不合法，请重新选择区间"
        if start < self._RANGE_MIN_DATE:
            return ("起始日期不能早于 " + self._fmt_date(self._RANGE_MIN_DATE)
                    + "（休市日表覆盖起点）")
        if start > end:
            return "起始日期不能晚于终止日期"
        return ""

    def _on_range_date_changed(self, which: str):
        """某个日期框被用户改动：只让该侧进入区间模式，另一侧保持原样。

        日线与分钟线区间互相独立：一键维护时各按各的区间补，互不覆盖。
        """
        if self._setting_dates:
            return
        setattr(self, "_range_dirty_" + which, True)
        start, end = self._daily_range() if which == "daily" else self._minute_range()
        self._save_range_memory(which, start, end)
        self._update_range_ui()

    @staticmethod
    def _apply_dates(start_edit, end_edit, start: str, end: str):
        try:
            start_edit.setDate(QDate(int(start[:4]), int(start[4:6]), int(start[6:8])))
            end_edit.setDate(QDate(int(end[:4]), int(end[4:6]), int(end[6:8])))
        except (TypeError, ValueError):
            pass

    def _save_range_memory(self, which: str, start: str, end: str):
        """编辑即记忆：重启后该侧仍进入区间模式（「恢复默认」可清除）。"""
        key_start, key_end = self._RANGE_KEYS[which]
        try:
            self._s.setValue(key_start, start)
            self._s.setValue(key_end, end)
        except Exception:
            pass

    def _clear_range_memory(self, which: str):
        for key in self._RANGE_KEYS[which]:
            try:
                self._s.remove(key)
            except Exception:
                pass

    def _read_range_memory(self, which: str):
        """读某一侧的区间记忆；缺键或格式不合法返回 None。"""
        key_start, key_end = self._RANGE_KEYS[which]
        try:
            start = str(self._s.value(key_start, "") or "")
            end = str(self._s.value(key_end, "") or "")
        except Exception:
            return None
        if len(start) != 8 or len(end) != 8 or not start.isdigit() or not end.isdigit():
            return None
        return start, end

    def _restore_range_memory(self) -> bool:
        """把两侧记忆各自回填到对应日期框并视为已设置；无有效记忆返回 False。

        旧版共用的 data/backfill/start_date|end_date 在此一次性迁移到两侧。

        终止日期统一钉到「最近一个已完成收盘的交易日」：记忆只保留起始日期，
        避免每次打开都停在上次手动设置的旧终止日（维护总是要补到最新交易日）。
        """
        self._migrate_legacy_range_memory()
        restored = {}
        for which in ("daily", "minute"):
            mem = self._read_range_memory(which)
            if mem:
                restored[which] = mem
        if not restored:
            return False
        self._setting_dates = True
        try:
            expected = self._expected_latest_trade_date()
            if "daily" in restored:
                start = min(restored["daily"][0], expected)
                self._apply_dates(self._start_edit, self._end_edit, start, expected)
            if "minute" in restored:
                start = min(restored["minute"][0], expected)
                self._apply_dates(self._minute_start_edit, self._minute_end_edit,
                                  start, expected)
        finally:
            self._setting_dates = False
        for which in restored:
            setattr(self, "_range_dirty_" + which, True)
        self._update_range_ui()
        return True

    def _migrate_legacy_range_memory(self):
        """旧版日线/分钟线共用一套区间键：升级后迁移到两侧各自的键，并清掉旧键。"""
        if self._read_range_memory("daily") or self._read_range_memory("minute"):
            return
        legacy_start, legacy_end = self._RANGE_LEGACY_KEYS
        try:
            start = str(self._s.value(legacy_start, "") or "")
            end = str(self._s.value(legacy_end, "") or "")
        except Exception:
            return
        if len(start) != 8 or len(end) != 8 or not start.isdigit() or not end.isdigit():
            return
        for which in ("daily", "minute"):
            self._save_range_memory(which, start, end)
        for key in self._RANGE_LEGACY_KEYS:
            try:
                self._s.remove(key)
            except Exception:
                pass

    def _reset_range_mode(self):
        """恢复默认：清掉两侧区间记忆，回到「有本地数据填本地最后日期」的默认填充。"""
        for which in ("daily", "minute"):
            self._clear_range_memory(which)
        for key in self._RANGE_LEGACY_KEYS:
            try:
                self._s.remove(key)
            except Exception:
                pass
        self._range_dirty_daily = False
        self._range_dirty_minute = False
        self._auto_detect()
        self._auto_detect()
        try:
            self._dl_log.append("[区间补全] 已恢复默认区间（按本地数据自动填充）")
        except Exception:
            pass

    def _range_button_label(self) -> str:
        """按钮文案：两侧各自标注（进入区间模式的一侧显示区间，另一侧显示「默认」）。"""
        parts = []
        for which, name in (("daily", "日线"), ("minute", "分钟")):
            if self._range_mode_of(which):
                parts.append(f"{name} {self._range_summary_of(which)}")
            else:
                parts.append(f"{name} 默认")
        return "一键维护（" + "；".join(parts) + "）"

    def _update_range_ui(self):
        """区间模式：维护按钮文案显示两侧区间并显示「恢复默认」；否则恢复原样。"""
        btn = getattr(self, "_maintain_btn", None)
        if btn is None:
            return
        self._maintain_btn_text = getattr(self, "_maintain_btn_text", btn.text())
        in_range = self._range_mode()
        btn.setText(self._range_button_label() if in_range else self._maintain_btn_text)
        reset = getattr(self, "_range_reset_btn", None)
        if reset is not None:
            reset.setVisible(in_range)
        lbl = getattr(self, "_smart_lbl", None)
        if lbl is not None and in_range:
            daily = self._range_summary_of("daily") if self._range_mode_daily() else "默认"
            minute = self._range_summary_of("minute") if self._range_mode_minute() else "默认"
            lbl.setText("区间模式：日线 " + daily + "（按起点补历史）；分钟线 " + minute
                        + "（受数据源深度限制，1分约 4~5 个月、15分约 2 年）")

    # ── 分钟线周期勾选持久化（与「任务配置」共用 task/minute_download/periods）──
    def _load_minute_period_checks(self):
        """按已保存的周期回填勾选；没有设置时默认 1 分钟 + 15 分钟都勾。"""
        raw = str(self._s.value("task/minute_download/periods", "1,15") or "1,15")
        parts = {p.strip() for p in raw.replace("，", ",").split(",") if p.strip()}
        self._minute_cb_1.setChecked("1" in parts)
        self._minute_cb_15.setChecked("15" in parts)
        if not (self._minute_cb_1.isChecked() or self._minute_cb_15.isChecked()):
            self._minute_cb_1.setChecked(True)

    def _on_minute_period_toggled(self, _checked=False):
        """勾选变化立即保存（自动下载与一键维护都读同一份周期设置）。"""
        c1 = self._minute_cb_1.isChecked()
        c15 = self._minute_cb_15.isChecked()
        if not (c1 or c15):
            # 至少保留一个周期：把刚取消的那个重新勾上
            box = self.sender()
            if isinstance(box, QCheckBox):
                box.blockSignals(True)
                box.setChecked(True)
                box.blockSignals(False)
            return
        periods = [str(p) for p, on in ((1, c1), (15, c15)) if on]
        self._s.setValue("task/minute_download/periods", ",".join(periods))

    def _start_maintenance(self):
        """一键维护：日线→复权→指数；分钟线开关开启时先补分钟线，审查/去重顺延到其后。"""
        if getattr(self, "_maintenance_busy", False):
            self._set_maintenance_stage("维护进行中，请勿重复点击")
            return
        self._maintenance_busy = True
        try:
            self._maintain_btn.setEnabled(False)
        except Exception:
            pass
        self._maintenance_mode = True
        minute_auto = bool(self._s.value(
            "task/minute_download/enabled", False, type=bool))
        self._defer_audit_after_minute = minute_auto
        self._set_maintenance_stage("维护中 - 扫描本地数据")
        # 后台已有自动维护/下载在跑时：接入其进度显示，避免“点了没反应”
        if self._adopt_running_download():
            return
        # 一键维护走后台安全的智能补全流程（下载前检查保留在“数据下载”页手动使用）
        begin = getattr(self._mw, "_begin_maint_report", None)
        if callable(begin):
            try:
                begin(self._get_data_dir())
            except Exception:
                pass
        self._do_download()

    def run_one_click_maintenance(self):
        """供任务配置等外部入口调用的一键维护接口。"""
        self._start_maintenance()

    def _adopt_running_download(self) -> bool:
        """主窗口已有下载任务在跑 → 把进度接到本维护页并返回 True（不再重复启动）。

        覆盖“启动自检自动维护已持下载锁、再点一键维护被静默跳过”的场景：
        显示正在进行的任务名与进度，任务结束自动收尾提示。
        """
        if not hasattr(self, "_mw"):
            return False
        for attr, label in (("_startup_download_worker", "启动自动维护"),
                            ("_bg_downloader", "后台日线下载"),
                            ("_bg_minute_downloader", "后台分钟线下载")):
            w = getattr(self._mw, attr, None)
            if w is None:
                continue
            is_running = getattr(w, "isRunning", None)
            if is_running is None or not is_running():
                continue
            self._adopted_worker = w
            self._adopted_label = label
            self._set_maintenance_stage(
                f"检测到「{label}」已在后台进行，正在接入进度显示…")
            for sig_name in ("sig_progress", "sig_log", "sig_finished"):
                sig = getattr(w, sig_name, None)
                if sig is None:
                    continue
                handler = getattr(self, "_on_adopted_" + sig_name[4:], None)
                if handler is not None:
                    try:
                        sig.connect(handler)
                    except Exception:
                        pass
            return True
        return False

    def _on_adopted_progress(self, cur, total, *_rest):
        """后台任务进度 → 概览维护进度条。"""
        if not hasattr(self, "_ov_prog") or not hasattr(self, "_ov_status"):
            return
        try:
            total = int(total or 0)
            cur = int(cur or 0)
            if total > 0 and cur >= 0:
                self._ov_prog.setRange(0, total)
                self._ov_prog.setValue(min(cur, total))
                self._ov_prog.setFormat(f"{cur}/{total}")
            else:
                self._ov_prog.setRange(0, 0)
        except Exception:
            self._ov_prog.setRange(0, 0)
        label = getattr(self, "_adopted_label", "后台下载")
        self._ov_status.setText(f"「{label}」进行中: {cur}/{total}")

    def _on_adopted_log(self, msg):
        """进度类后台日志直接反映到状态行（如 84% 4369/5154）。"""
        text = str(msg or "")
        if "%" in text and "/" in text and hasattr(self, "_ov_status"):
            label = getattr(self, "_adopted_label", "后台下载")
            self._ov_status.setText(f"「{label}」{text.rsplit('] ', 1)[-1][:90]}")

    def _on_adopted_finished(self, *_result):
        """后台任务收尾：断开接管并提示完成。"""
        for attr, label in (("_startup_download_worker", "启动自动维护"),
                            ("_bg_downloader", "后台日线下载"),
                            ("_bg_minute_downloader", "后台分钟线下载")):
            w = getattr(self._mw, attr, None)
            if w is None or w is not getattr(self, "_adopted_worker", None):
                continue
            for sig_name in ("sig_progress", "sig_log", "sig_finished"):
                sig = getattr(w, sig_name, None)
                if sig is None:
                    continue
                try:
                    sig.disconnect(self)
                except Exception:
                    pass
            break
        self._adopted_worker = None
        self._maintenance_mode = False
        if hasattr(self, "_ov_prog"):
            self._ov_prog.setVisible(False)
        label = getattr(self, "_adopted_label", "后台任务")
        if hasattr(self, "_ov_status"):
            self._ov_status.setText(f"「{label}」已完成（缺失数据已补齐）")

    def _start_overview_integrity(self):
        """兼容旧入口：转到数据下载页并启动日线完整性检查。"""
        if hasattr(self, "_nav"):
            self._nav.setCurrentRow(1)
        self._start_daily_integrity_check()

    def _start_daily_integrity_check(self):
        worker = getattr(self, "_daily_check_worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.information(self, "完整性检查", "日线完整性检查已在后台运行")
            return
        data_dir = self._get_data_dir()
        if not data_dir or not os.path.isdir(data_dir):
            QMessageBox.warning(self, "提示", "请先选择有效的数据目录")
            return
        self._daily_check_btn.setEnabled(False)
        self._daily_check_status.setText("检查中...")
        self._daily_check_worker = _DailyIntegrityWorker(data_dir)
        self._wire_safe_error(self._daily_check_worker)
        self._daily_check_worker.sig_progress.connect(self._on_daily_check_progress)
        self._daily_check_worker.sig_log.connect(self._on_daily_check_log)
        self._daily_check_worker.sig_finished.connect(self._on_daily_check_finished)
        self._daily_check_worker.start()

    def _on_daily_check_progress(self, cur, total):
        self._dl_prog.setVisible(True)
        self._dl_prog.setMaximum(max(total, 1))
        self._dl_prog.setValue(cur)
        self._dl_prog.setFormat("日线完整性检查 %v / %m")

    def _show_dl_log(self):
        return

    def _on_daily_check_log(self, msg):
        self._dl_log.append_prefix("[日线检查] ", msg)

    def _on_daily_check_finished(self, report):
        self._daily_check_btn.setEnabled(True)
        self._dl_prog.setVisible(False)
        if report is None:
            self._daily_check_status.setText("检查失败")
            self._daily_integrity_state = "issue"
            self._dl_log.append_prefix("[日线检查] ", "[日线] 完整性检查失败")
            self._sync_integrity_state()
            if getattr(self, "_full_check_mode", False):
                self._full_check_mode = False
                if hasattr(self, "_ov_integrity_btn"):
                    self._ov_integrity_btn.setEnabled(True)
            return
        self._dl_log.append_prefix(
            "[日线检查] ",
            f"[日线] 完整性检查完成: 共 {report.total_files} 只 正常 {report.total_ok} 只 "
            f"缺口 {report.gaps} 天 损坏 {report.corrupted} 只 缺失 {report.missing} 只")
        has_issue = (report.gaps > 0 or report.corrupted > 0 or report.missing > 0
                     or report.coverage_incomplete)
        self._daily_check_status.setText("异常" if has_issue else "正常")
        self._daily_integrity_state = "issue" if has_issue else "ok"
        self._sync_integrity_state()
        if getattr(self, "_full_check_mode", False):
            self._start_minute_integrity_check()

    def _start_full_integrity_check(self):
        """执行日线完整性检查，完成后自动检查分钟线。"""
        daily_running = getattr(self, "_daily_check_worker", None)
        minute_running = getattr(self, "_minute_check_worker", None)
        if (daily_running is not None and daily_running.isRunning()) or (
                minute_running is not None and minute_running.isRunning()):
            QMessageBox.information(self, "完整性检查", "日线或分钟线完整性检查已在后台运行")
            return
        self._full_check_mode = True
        self._daily_integrity_state = None
        self._minute_integrity_state = None
        if hasattr(self, "_ov_integrity_btn"):
            self._ov_integrity_btn.setEnabled(False)
        if hasattr(self, "_integrity_card"):
            self._integrity_card.set_light("yellow")
            self._ov_audit_lbl.setText("检查中...")
        self._start_daily_integrity_check()

    def _sync_integrity_state(self):
        """同步数据完整性与重复数据卡片的状态灯和按钮。"""
        daily = getattr(self, "_daily_integrity_state", None)
        minute = getattr(self, "_minute_integrity_state", None)
        issue = daily == "issue" or minute == "issue"
        all_ok = daily == "ok" and minute == "ok"

        if not hasattr(self, "_integrity_card"):
            return
        if issue:
            self._integrity_card.set_light("red")
            self._ov_audit_lbl.setText("日线/分钟线存在异常")
        elif all_ok:
            self._integrity_card.set_light("green")
            self._ov_audit_lbl.setText("检查通过")
        else:
            self._integrity_card.set_light("yellow")
            self._ov_audit_lbl.setText("未检查")

        if hasattr(self, "_dedupe_card") and hasattr(self, "_dedupe_btn"):
            if issue:
                self._dedupe_card.set_light("red")
                self._ov_dedupe_lbl.setText("检查异常，需清理")
                self._dedupe_btn.setEnabled(True)
                self._dedupe_btn.setStyleSheet(self._primary_btn_qss())
            elif all_ok:
                self._dedupe_card.set_light("green")
                self._ov_dedupe_lbl.setText("检查通过，无需清理")
                self._dedupe_btn.setEnabled(False)
                self._dedupe_btn.setStyleSheet(self._secondary_btn_qss())
            else:
                self._dedupe_card.set_light("yellow")
                self._ov_dedupe_lbl.setText("未检查")
                self._dedupe_btn.setEnabled(False)
                self._dedupe_btn.setStyleSheet(self._secondary_btn_qss())


    def _start_minute_integrity_check(self):
        worker = getattr(self, "_minute_check_worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.information(self, "完整性检查", "分钟线完整性检查已在后台运行")
            return
        periods = []
        if self._minute_cb_1.isChecked():
            periods.append(1)
        if self._minute_cb_15.isChecked():
            periods.append(15)
        if not periods:
            QMessageBox.warning(self, "提示", "请至少选择一个周期")
            return
        start_date = self._minute_start_edit.date().toString("yyyyMMdd")
        end_date = self._minute_end_edit.date().toString("yyyyMMdd")
        if start_date > end_date:
            QMessageBox.warning(self, "提示", "分钟线起始日期不能晚于终止日期")
            return
        self._minute_check_btn.setEnabled(False)
        self._minute_check_status.setText("检查中...")
        self._minute_check_worker = _MinuteIntegrityWorker(
            self._get_data_dir(), start_date, end_date, periods)
        self._wire_safe_error(self._minute_check_worker)
        self._minute_check_worker.sig_progress.connect(self._on_minute_check_progress)
        self._minute_check_worker.sig_log.connect(self._on_minute_check_log)
        self._minute_check_worker.sig_finished.connect(self._on_minute_check_finished)
        self._minute_check_worker.start()

    def _on_minute_check_progress(self, cur, total):
        self._minute_prog.setMaximum(max(total, 1))
        self._minute_prog.setValue(cur)

    def _show_minute_log(self):
        return

    def _on_minute_check_log(self, msg):
        self._minute_log_edit.append_prefix("[分钟检查] ", msg)

    def _on_minute_check_finished(self, result):
        self._minute_check_btn.setEnabled(True)
        result = result or {}
        periods = result.get("periods") or {}
        has_issue = False
        parts = []
        for period, st in sorted(periods.items()):
            gap_cnt = sum(len(v) for v in (st.get("gap_days") or {}).values())
            missing_cnt = len(st.get("missing_codes", []))
            parts.append(
                f"{period}分: 检查{st.get('checked', 0)} 缺{missing_cnt} 缺口{gap_cnt}")
            if missing_cnt or gap_cnt:
                has_issue = True
        text = " | ".join(parts) if parts else "分钟线检查无结果"
        self._minute_check_status.setText("异常" if has_issue else "正常")
        self._minute_log_edit.append_prefix(
            "[分钟检查] ", "[分钟线] 完整性检查完成: " + text)
        self._minute_integrity_state = "issue" if has_issue else "ok"
        if hasattr(self, "_minute_card"):
            self._minute_card.set_light("red" if has_issue else "green")
            self._ov_minute_lbl.setText("分钟线: " + text)
        self._sync_integrity_state()
        if getattr(self, "_full_check_mode", False):
            self._full_check_mode = False
            if hasattr(self, "_ov_integrity_btn"):
                self._ov_integrity_btn.setEnabled(True)


    def _start_factor_cache(self):
        worker = getattr(self, "_factor_worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.information(self, "复权因子", "复权因子缓存已在后台运行")
            return
        data_dir = self._get_data_dir()
        if not data_dir or not os.path.isdir(data_dir):
            QMessageBox.warning(self, "提示", "请先选择有效的数据目录")
            return
        self._factor_btn.setEnabled(False)
        self._ov_factor_lbl.setText("正在重新缓存复权因子...")
        self._factor_worker = _AdjustFactorWorker(data_dir)
        self._wire_safe_error(self._factor_worker)
        self._factor_worker.sig_log.connect(self._on_factor_log)
        self._factor_worker.sig_finished.connect(self._on_factor_finished)
        self._factor_worker.start()

    def _on_factor_log(self, msg):
        if hasattr(self, "_ov_factor_lbl"):
            self._ov_factor_lbl.setText(msg)

    def _on_factor_finished(self, result):
        self._factor_btn.setEnabled(True)
        result = result or {}
        if result.get("error") == "download_active":
            self._ov_factor_lbl.setText("已有下载任务在运行，本次跳过")
            return
        if result.get("error"):
            self._ov_factor_lbl.setText("复权因子缓存失败: " + str(result["error"]))
            return
        self._ov_factor_lbl.setText(
            "已缓存 %d | 新增 %d | 失败 %d" % (
                result.get("total", 0), result.get("downloaded", 0),
                result.get("failed", 0)))
        self._update_factor_status()

    def _start_holiday_calibrate(self):
        worker = getattr(self, "_holiday_worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.information(self, "节假日校准", "节假日校准已在后台运行")
            return
        # 每年一次：当年已校准且本地有当年行情时不再重复校准（本地真无数据仍会放行）
        try:
            from engine.holiday_verify import calibration_done
            data_dir = self._get_data_dir()
            if data_dir and calibration_done(data_dir):
                QMessageBox.information(
                    self, "节假日校准",
                    "本年已校准且本地有当年行情，无需重复校准（默认每年一次）。")
                return
        except Exception:
            pass
        self._holiday_btn.setEnabled(False)
        self._ov_holiday_lbl.setText("正在校准节假日...")
        self._holiday_worker = _HolidayWorker()
        self._wire_safe_error(self._holiday_worker)
        self._holiday_worker.sig_log.connect(self._on_holiday_log)
        self._holiday_worker.sig_finished.connect(self._on_holiday_finished)
        self._holiday_worker.start()

    def _on_holiday_log(self, msg):
        if hasattr(self, "_ov_holiday_lbl"):
            self._ov_holiday_lbl.setText(msg)

    def _on_holiday_finished(self, result):
        self._holiday_btn.setEnabled(True)
        result = result or {}
        if result.get("error"):
            self._ov_holiday_lbl.setText("节假日校准异常: " + str(result["error"]))
            return
        ok = result.get("ok") or []
        failed = result.get("failed") or []
        last = (result.get("status") or {}).get("last_check") or {}
        if ok:
            text = "官方节假日已更新: " + ", ".join(ok) + " 年"
            # 当年官方校准成功 → 记下「本年已校准」，后续维护/立即校准据此跳过
            try:
                from engine.holiday_verify import mark_calibrated
                y = datetime.now().year
                if str(y) in ok:
                    mark_calibrated(self._get_data_dir(), y)
            except Exception:
                pass
        elif failed:
            # 失败要分清「年份未发布 / 数据不完整 / 数据源不可用」三类，
            # 不能一律说“数据源不可用”（会把未公布的次年安排报成故障）
            parts = ["%s 年%s" % (y, _HOLIDAY_REASON_TEXT.get(
                (last.get(y) or {}).get("reason"), "校准失败"))
                for y in failed]
            text = "未校准: " + "，".join(parts)
        else:
            text = "官方节假日已是最新"
        updated = result.get("updated") or ""
        if updated:
            text += " | 最近更新 " + updated
        self._ov_holiday_lbl.setText(text)

    def _set_maintenance_stage(self, text, busy=True):
        """更新概览页维护阶段；busy 模式用于无法预知总量的扫描/审查。"""
        if not hasattr(self, "_ov_prog") or not hasattr(self, "_ov_status"):
            return
        self._ov_prog.setVisible(True)
        if busy:
            self._ov_prog.setRange(0, 0)
        else:
            self._ov_prog.setRange(0, 100)
            self._ov_prog.setValue(100)
        self._ov_prog.setFormat(text)
        self._ov_status.setText(text)

    def _finish_maintenance(self):
        """日线流程结束后，如开启自动分钟线则顺延；未开启时如实提示。"""
        if not getattr(self, "_maintenance_mode", False):
            return
        self._maintenance_mode = False
        minute_on = bool(self._s.value("task/minute_download/enabled", False, type=bool))
        self._ov_prog.setVisible(False)
        if minute_on and hasattr(self._mw, "_auto_start_minute_download"):
            # 区间模式：分钟线按自身区间补齐（源端深度自然截止）；非区间保持现状调用形式
            if self._range_mode_minute():
                r_start, r_end = self._minute_range()
                self._mw._auto_start_minute_download(
                    audit_after=bool(getattr(self, "_defer_audit_after_minute", False)),
                    start_date=r_start, end_date=r_end)
            elif getattr(self, "_defer_audit_after_minute", False):
                self._mw._auto_start_minute_download(audit_after=True)
            else:
                self._mw._auto_start_minute_download()
            self._ov_status.setText("维护完成 - 分钟线已在后台继续")
            w = getattr(self._mw, "_bg_minute_downloader", None)
            if not (w is not None and w.isRunning()):
                # 分钟线没跑起来（例如已有重任务顺延）→ 别等它，直接出维护报告
                fin = getattr(self._mw, "_finish_maint_report", None)
                if callable(fin):
                    try:
                        fin()
                    except Exception:
                        pass
        elif minute_on:
            self._ov_status.setText("维护完成 - 分钟线未自动触发，请点分钟线卡片「开始补充」")
        else:
            self._ov_status.setText(
                "维护完成 - 分钟线开关未开启未补；如需分钟线请开启开关或点「开始补充」")

    def _on_download_thread_finished(self):
        self._finish_maintenance()

    def _start_manual_dedupe(self):
        """后台清理本地 .day/.lc1/.lc15 中的重复记录；关闭对话框不中断任务。"""
        worker = getattr(self, "_dedupe_worker", None)
        if worker is not None and worker.isRunning():
            QMessageBox.information(self, "清理", "清理重复数据已在后台运行")
            return
        data_dir = self._get_data_dir()
        if not data_dir or not os.path.isdir(data_dir):
            QMessageBox.warning(self, "提示", "请先选择有效的数据目录")
            return
        if QMessageBox.question(
                self, "清理重复数据",
                "将扫描并就地清理行情文件中的重复记录，无法撤销。\n"
                "是否继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._dedupe_btn.setEnabled(False)
        self._ov_prog.setVisible(True)
        self._ov_prog.setRange(0, 0)
        self._ov_prog.setFormat("清理重复数据...")
        self._ov_status.setText("清理重复数据中...")
        self._dedupe_worker = _DedupeWorker(data_dir)
        self._wire_safe_error(self._dedupe_worker)
        self._dedupe_worker.sig_log.connect(self._on_dedupe_log)
        self._dedupe_worker.sig_finished.connect(self._on_dedupe_finished)
        self._dedupe_worker.start()

    def _on_dedupe_log(self, msg):
        if hasattr(self, "_ov_status"):
            self._ov_status.setText(msg)

    def _on_dedupe_finished(self, result):
        self._dedupe_btn.setEnabled(True)
        self._ov_prog.setVisible(False)
        result = result or {}
        if result.get("error"):
            self._ov_status.setText("清理失败: " + str(result["error"]))
            return
        self._update_overview_dedupe(result)
        self._ov_status.setText("清理完成")

    def _update_overview_dedupe(self, dedupe):
        """更新概览页去重结论与状态灯。"""
        if not hasattr(self, "_ov_dedupe_lbl") or not dedupe:
            return
        errors = int(dedupe.get("errors", 0))
        removed = int(dedupe.get("duplicates_removed", 0))
        self._ov_dedupe_lbl.setText(
            "去重: 扫描 %d | 重写 %d | 清除重复 %d | 错误 %d" % (
                dedupe.get("scanned", 0), dedupe.get("rewritten", 0),
                removed, errors))
        if hasattr(self, "_dedupe_card"):
            self._dedupe_card.set_light("green" if errors == 0 else "red")


    def _update_overview_local(self, latest, today):
        """更新概览页的日线状态卡（只读/展示；目录计数在后台算）。"""
        self._overview_latest = latest
        self._overview_today = today
        expected = self._expected_latest_trade_date()
        counts = getattr(self, "_overview_counts", None)
        day_count = counts[0] if counts is not None else None
        if latest:
            day_text = f"日线 {day_count} 只" if day_count is not None else "日线统计中..."
            text = (
                f"本地最新 {latest[:4]}-{latest[4:6]}-{latest[6:8]} | "
                f"最新交易日 {expected[:4]}-{expected[4:6]}-{expected[6:8]} | {day_text}")
            state = "green" if latest >= expected else "red"
        else:
            text = "未检测到 .day 数据"
            state = "red" if expected else "yellow"
        if hasattr(self, "_ov_local_lbl"):
            self._ov_local_lbl.setText(text)
        if hasattr(self, "_daily_card"):
            self._daily_card.set_light(state)
        self._update_factor_status()
        self._update_holiday_status()
        if counts is None:
            # 首次/目录变化：后台统计，UI 先显示“统计中...”（不阻塞主线程）
            self._request_overview_counts_async()

    def _request_overview_counts_async(self, data_dir=None):
        if getattr(self, "_overview_counts_loading", False):
            return
        self._overview_counts_loading = True
        data_dir = data_dir or self._get_data_dir()
        try:
            import threading

            def _work(d=data_dir):
                try:
                    dc = self._count_day_files(d)
                    fc = self._count_factor_files(d)
                except Exception:
                    dc = fc = None
                try:
                    self._sig_overview_counts.emit(d, dc, fc)
                except Exception:
                    pass

            threading.Thread(target=_work, name="overview-counts", daemon=True).start()
        except Exception:
            self._overview_counts_loading = False

    def _on_overview_counts_ready(self, data_dir, day_count, factor_count):
        self._overview_counts_loading = False
        try:
            if data_dir != self._get_data_dir():
                return
            if day_count is None or factor_count is None:
                return
            self._overview_counts = (int(day_count), int(factor_count))
            self._update_overview_local(getattr(self, "_overview_latest", ""),
                                        getattr(self, "_overview_today", ""))
        except Exception:
            pass

    def _expected_latest_trade_date(self):
        """最近一个已完成收盘的交易日；当日 15:00 前不把当日算作应完成日。"""
        try:
            from domain.calendar import is_trade_day
            now = datetime.now()
            d = now
            while True:
                if is_trade_day(d):
                    if d.date() == now.date() and (
                            now.hour < 15 or (now.hour == 15 and now.minute < 30)):
                        d -= timedelta(days=1)
                        continue
                    return d.strftime("%Y%m%d")
                d -= timedelta(days=1)
        except Exception:
            now = datetime.now()
            d = now - timedelta(days=1) if (
                now.hour < 15 or (now.hour == 15 and now.minute < 30)) else now
            while d.weekday() >= 5:
                d -= timedelta(days=1)
            return d.strftime("%Y%m%d")

    def _trade_day_back(self, date_str, count):
        """从 date_str 往前数 count 个交易日。"""
        try:
            from domain.calendar import is_trade_day
            d = datetime.strptime(date_str, "%Y%m%d")
            found = 0
            while found < count:
                d -= timedelta(days=1)
                if is_trade_day(d):
                    found += 1
            return d.strftime("%Y%m%d")
        except Exception:
            d = datetime.strptime(date_str, "%Y%m%d") - timedelta(days=max(1, count * 2))
            return d.strftime("%Y%m%d")

    def _update_factor_status(self):
        if not hasattr(self, "_ov_factor_lbl"):
            return
        data_dir = self._get_data_dir()
        counts = getattr(self, "_overview_counts", None)
        if counts is None:
            self._ov_factor_lbl.setText("统计中...")
            if hasattr(self, "_factor_card"):
                self._factor_card.set_light("yellow")
            return
        day_count, factor_count = counts
        if day_count == 0:
            text = "未检测到日线数据"
            state = "yellow"
        elif factor_count == 0:
            text = "未缓存"
            state = "red"
        elif factor_count < day_count:
            text = f"已缓存 {factor_count}/{day_count}"
            state = "red"
        else:
            text = f"已缓存 {factor_count}/{day_count}"
            state = "green"
        self._ov_factor_lbl.setText(text)
        if hasattr(self, "_factor_card"):
            self._factor_card.set_light(state)

    def _count_day_files(self, data_dir):
        total = 0
        for mkt in ("sh", "sz"):
            lday = os.path.join(data_dir, "vipdoc", mkt, "lday")
            if os.path.isdir(lday):
                total += _cached_file_count(lday, ".day")
        return total

    def _count_factor_files(self, data_dir):
        xdxr_dir = os.path.join(data_dir, "xdxr")
        if not os.path.isdir(xdxr_dir):
            return 0
        return _cached_file_count(xdxr_dir, ".json")

    def _update_holiday_status(self):
        if not hasattr(self, "_ov_holiday_lbl"):
            return
        try:
            from domain.calendar import holiday_status
            status = holiday_status()
        except Exception:
            self._ov_holiday_lbl.setText("节假日校准状态不可用")
            if hasattr(self, "_holiday_card"):
                self._holiday_card.set_light("red")
            return
        years = status.get("years") or {}
        official = sum(1 for info in years.values() if info.get("source") == "official")
        estimated = sum(1 for info in years.values() if info.get("source") == "estimated")
        updated = status.get("updated") or ""
        now_year = str(datetime.now().year)
        has_current_official = any(
            y == now_year and info.get("source") == "official"
            for y, info in years.items())
        if official:
            text = f"官方校准 {official} 年"
            state = "green" if has_current_official else "yellow"
        elif estimated:
            text = f"预估日历 {estimated} 年"
            state = "yellow"
        else:
            text = "未校准"
            state = "red"
        if updated:
            text += " | 更新 " + updated
        # 来源与复核期：用户口径「缓存不进发布包，但来源 / 取数时间要能查到」——
        # 概览页直接读出来源与待复核年份，不用去翻 data/holidays_cache.json
        src_years = [y for y, info in years.items() if info.get("sources")]
        if src_years:
            y0 = sorted(src_years)[-1]
            text += " | %s 来源 %s" % (y0, "、".join(sorted(years[y0]["sources"])))
        stale = status.get("stale_years") or []
        if stale:
            text += " | 待复核 " + ",".join(stale)
        self._ov_holiday_lbl.setText(text)
        if hasattr(self, "_holiday_card"):
            self._holiday_card.set_light(state)

    def _build_download_tab(self):
        tab = QWidget()
        lay = QHBoxLayout(tab)
        lay.setSpacing(10)
        lay.setContentsMargins(0, 0, 0, 0)

        p = self._palette
        box_style = (
            f"QGroupBox {{ background: {p['panel']}; border: 1px solid {p['border']}; "
            f"border-radius: 6px; margin-top: 8px; padding-top: 4px; font-weight: bold; "
            f"color: {p['text']}; }}"
            "QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 2px; }")

        left = QGroupBox("日线数据")
        left.setStyleSheet(box_style)
        ll = QVBoxLayout(left)
        ll.setSpacing(8)
        self._build_daily_column(ll)

        right = QGroupBox("分钟线数据")
        right.setStyleSheet(box_style)
        rl = QVBoxLayout(right)
        rl.setSpacing(8)
        self._build_minute_column(rl)

        lay.addWidget(left, 1)
        lay.addWidget(right, 1)
        self._stack.addWidget(tab)

    def _build_daily_column(self, lay):
        lay.setSpacing(scaled_size(8))
        date_row = QVBoxLayout()
        date_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))

        start_row = QHBoxLayout()
        start_row.setSpacing(scaled_size(8))
        start_row.addWidget(QLabel("起始日期:"))
        self._start_edit = QDateEdit()
        self._start_edit.setMinimumWidth(scaled_size(theme_tokens.SIZE['date_min_w']))
        self._start_edit.setCalendarPopup(True)
        self._start_edit.setDisplayFormat("yyyy-MM-dd")
        start_row.addWidget(self._start_edit, 1)
        date_row.addLayout(start_row)

        end_row = QHBoxLayout()
        end_row.setSpacing(scaled_size(8))
        end_row.addWidget(QLabel("终止日期:"))
        self._end_edit = QDateEdit()
        self._end_edit.setMinimumWidth(scaled_size(theme_tokens.SIZE['date_min_w']))
        self._end_edit.setCalendarPopup(True)
        self._end_edit.setDate(QDate.currentDate())
        self._end_edit.setDisplayFormat("yyyy-MM-dd")
        end_row.addWidget(self._end_edit, 1)
        date_row.addLayout(end_row)
        lay.addLayout(date_row)

        self._smart_lbl = QLabel("")
        self._smart_lbl.setStyleSheet(
            f"color: {self._palette['info']}; "
            f"font-size: {fs(theme_tokens.FONT['sm'])}px; padding: 4px 0;")
        self._smart_lbl.setWordWrap(True)
        lay.addWidget(self._smart_lbl)

        check_row = QHBoxLayout()
        check_row.setSpacing(scaled_size(8))
        self._daily_check_btn = QPushButton("完整性检查（仅日线）")
        self._daily_check_btn.setMinimumHeight(scaled_size(32))
        self._daily_check_btn.setStyleSheet(self._secondary_btn_qss())
        self._daily_check_btn.clicked.connect(self._start_daily_integrity_check)
        check_row.addWidget(self._daily_check_btn)
        self._daily_check_status = QLabel("未检查")
        self._daily_check_status.setStyleSheet(
            f"color: {self._palette['muted']}; "
            f"font-size: {fs(theme_tokens.FONT['sm'])}px;")
        check_row.addWidget(self._daily_check_status, 1)
        lay.addLayout(check_row)

        self._dl_prog = QProgressBar()
        self._dl_prog.setVisible(False)
        self._dl_prog.setFormat("%v / %m")
        lay.addWidget(self._dl_prog)

        self._dl_log = _ForwardingLog(self, "[下载] ")
        self._dl_log.setReadOnly(True)
        self._dl_log.setMinimumHeight(scaled_size(80))
        self._dl_log.setMaximumHeight(scaled_size(120))
        self._dl_log.setStyleSheet(self._log_qss())
        self._dl_log.setVisible(False)
        lay.addWidget(self._dl_log)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(scaled_size(8))
        self._int_check_before_dl = QCheckBox("下载前检查数据完整性")
        saved_pre = self._s.value("task/data_sync/precheck", "1")
        self._int_check_before_dl.setChecked(str(saved_pre) != "0")
        self._int_check_before_dl.setVisible(False)
        self._int_check_before_dl.toggled.connect(
            lambda on: self._s.setValue("task/data_sync/precheck", "1" if on else "0"))
        btn_row.addWidget(self._int_check_before_dl)
        btn_row.addSpacing(scaled_size(8))
        self._dl_btn = QPushButton("开始补充")
        self._dl_btn.setMinimumSize(scaled_size(116), scaled_size(38))
        self._dl_btn.setStyleSheet(self._primary_btn_qss())
        self._dl_btn.clicked.connect(self._start_download)
        btn_row.addWidget(self._dl_btn)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setMinimumSize(scaled_size(116), scaled_size(38))
        self._stop_btn.setStyleSheet(self._secondary_btn_qss())
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._stop_download)
        btn_row.addWidget(self._stop_btn)
        btn_row.addStretch()
        lay.addLayout(btn_row)

    def _build_minute_column(self, lay):
        lay.setSpacing(scaled_size(8))
        date_row = QVBoxLayout()
        date_row.setSpacing(scaled_size(theme_tokens.SPACE["sm"]))

        start_row = QHBoxLayout()
        start_row.setSpacing(scaled_size(8))
        start_row.addWidget(QLabel("起始日期:"))
        self._minute_start_edit = QDateEdit()
        self._minute_start_edit.setMinimumWidth(scaled_size(theme_tokens.SIZE['date_min_w']))
        self._minute_start_edit.setCalendarPopup(True)
        self._minute_start_edit.setDisplayFormat("yyyy-MM-dd")
        start_row.addWidget(self._minute_start_edit, 1)
        date_row.addLayout(start_row)

        end_row = QHBoxLayout()
        end_row.setSpacing(scaled_size(8))
        end_row.addWidget(QLabel("终止日期:"))
        self._minute_end_edit = QDateEdit()
        self._minute_end_edit.setMinimumWidth(scaled_size(theme_tokens.SIZE['date_min_w']))
        self._minute_end_edit.setCalendarPopup(True)
        self._minute_end_edit.setDate(QDate.currentDate())
        self._minute_end_edit.setDisplayFormat("yyyy-MM-dd")
        end_row.addWidget(self._minute_end_edit, 1)
        date_row.addLayout(end_row)
        lay.addLayout(date_row)

        period_row = QHBoxLayout()
        period_row.setSpacing(scaled_size(8))
        self._minute_cb_1 = QCheckBox("1分钟")
        self._minute_cb_15 = QCheckBox("15分钟")
        # 勾选状态从 task/minute_download/periods 读回（与任务配置同一份），
        # 改勾选立即落盘 —— 之前写死“全勾”，取消的 15 分钟关掉再开又变回勾选。
        self._load_minute_period_checks()
        self._minute_cb_1.toggled.connect(self._on_minute_period_toggled)
        self._minute_cb_15.toggled.connect(self._on_minute_period_toggled)
        period_row.addWidget(self._minute_cb_1)
        period_row.addWidget(self._minute_cb_15)
        period_row.addStretch()
        self._minute_depth_combo = QComboBox()
        self._minute_depth_combo.addItems(["1", "3", "5", "10", "22", "30"])
        self._minute_depth_combo.setCurrentText("22")
        self._minute_depth_combo.setVisible(False)
        lay.addLayout(period_row)

        check_row = QHBoxLayout()
        check_row.setSpacing(scaled_size(8))
        self._minute_check_btn = QPushButton("完整性检查（分钟线）")
        self._minute_check_btn.setMinimumHeight(scaled_size(32))
        self._minute_check_btn.setStyleSheet(self._secondary_btn_qss())
        self._minute_check_btn.clicked.connect(self._start_minute_integrity_check)
        check_row.addWidget(self._minute_check_btn)
        self._minute_check_status = QLabel("未检查")
        self._minute_check_status.setStyleSheet(
            f"color: {self._palette['muted']}; font-size: {fs(12)}px;")
        check_row.addWidget(self._minute_check_status, 1)
        lay.addLayout(check_row)

        self._minute_prog = QProgressBar()
        lay.addWidget(self._minute_prog)

        self._minute_log_edit = _ForwardingLog(self, "[分钟] ")
        self._minute_log_edit.setReadOnly(True)
        self._minute_log_edit.setMinimumHeight(scaled_size(80))
        self._minute_log_edit.setMaximumHeight(scaled_size(120))
        self._minute_log_edit.setStyleSheet(self._log_qss())
        self._minute_log_edit.setVisible(False)
        lay.addWidget(self._minute_log_edit)

        minute_btn_row = QHBoxLayout()
        minute_btn_row.setSpacing(scaled_size(8))
        self._minute_btn = QPushButton("开始补充")
        self._minute_btn.setMinimumSize(scaled_size(116), scaled_size(38))
        self._minute_btn.setStyleSheet(self._primary_btn_qss())
        self._minute_btn.clicked.connect(self._start_minute_download)
        minute_btn_row.addWidget(self._minute_btn)
        self._minute_stop_btn = QPushButton("停止")
        self._minute_stop_btn.setMinimumSize(scaled_size(116), scaled_size(38))
        self._minute_stop_btn.setStyleSheet(self._secondary_btn_qss())
        self._minute_stop_btn.setEnabled(False)
        self._minute_stop_btn.clicked.connect(self._stop_minute_download)
        minute_btn_row.addWidget(self._minute_stop_btn)
        minute_btn_row.addStretch()
        lay.addLayout(minute_btn_row)

        # 临时 NewTruView（Tushare 兼容接口）补更早 1 分钟。Token 只保存于本次输入框
        # 与 worker 内存：不写 settings、不写日志；点击开始后会清空输入框。
        ts_row = QHBoxLayout()
        ts_row.setSpacing(scaled_size(8))
        ts_row.addWidget(QLabel("临时补旧1分钟:"))
        self._ts_token_edit = QLineEdit()
        self._ts_token_edit.setEchoMode(QLineEdit.Password)
        self._ts_token_edit.setPlaceholderText("粘贴 tuaremax 访问凭证（仅本次，不保存）")
        ts_row.addWidget(self._ts_token_edit, 1)
        self._ts_only_cur_chk = QCheckBox("仅当前股票")
        self._ts_only_cur_chk.setChecked(True)
        ts_row.addWidget(self._ts_only_cur_chk)
        self._ts_btn = QPushButton("补更早(临时)")
        self._ts_btn.setMinimumHeight(scaled_size(32))
        self._ts_btn.setStyleSheet(self._secondary_btn_qss())
        self._ts_btn.clicked.connect(self._start_newtruview_backfill)
        ts_row.addWidget(self._ts_btn)
        lay.addLayout(ts_row)
        self._ts_hint_lbl = QLabel("Tushare(tuaremax) 1分钟从 2021-11-23 起；按 2026→2025→…逐月倒序补；全市场耗时很大，默认仅当前股票")
        self._ts_hint_lbl.setStyleSheet(f"color: {self._palette['muted']}; font-size: {fs(11)}px;")
        self._ts_hint_lbl.setWordWrap(True)
        lay.addWidget(self._ts_hint_lbl)

    def _build_integrity_tab(self):
        p2 = self._palette
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setSpacing(8)

        info = QLabel(chr(25195) + chr(25551) + chr(25968) + chr(25454) + chr(30446) + chr(24405) + chr(65292) +
                       chr(26816) + chr(26597) + chr(21508) + chr(32929) + chr(31080) + chr(32) + chr(46) + chr(100) + chr(97) + chr(121) +
                       chr(32) + chr(25991) + chr(20214) + chr(30340) + chr(35206) + chr(30422) + chr(33539) + chr(22260) + chr(21644) +
                       chr(23436) + chr(25972) + chr(24615) + chr(12290))
        info.setWordWrap(True)
        info.setStyleSheet(
            f"color: {self._palette['muted']}; "
            f"font-size: {fs(theme_tokens.FONT['sm'])}px;")
        lay.addWidget(info)

        self._int_btn = QPushButton(chr(21047) + chr(26032) + chr(25968) + chr(25454) + chr(23436) + chr(25972) + chr(24615) + chr(25253) + chr(21578))
        self._int_btn.setMinimumHeight(scaled_size(36))
        self._int_btn.clicked.connect(self._refresh_integrity)
        lay.addWidget(self._int_btn)

        self._int_repair_btn = QPushButton("修复缺失数据")
        self._int_repair_btn.setMinimumHeight(scaled_size(36))
        self._int_repair_btn.setEnabled(False)
        self._int_repair_btn.setStyleSheet(
            f"QPushButton {{ background: {p2['danger_hover']}; color: {p2['on_primary']}; "
            f"border: 1px solid {p2['danger']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 16px; font-size: {fs(theme_tokens.FONT['base'])}px; }}"
            f"QPushButton:hover {{ background: {p2['danger']}; }}"
            f"QPushButton:disabled {{ background: {p2['btn_bg']}; "
            f"color: {p2['disabled_border']}; }}")
        self._int_repair_btn.clicked.connect(self._start_repair)
        lay.addWidget(self._int_repair_btn)

        self._int_prog = QProgressBar()
        self._int_prog.setVisible(False)
        self._int_prog.setFormat("%v / %m")
        lay.addWidget(self._int_prog)

        self._int_report = QTextEdit()
        self._int_report.setReadOnly(True)
        self._int_report.setStyleSheet(
            f"background: {self._palette['canvas_deep']}; color: {self._palette['text']}; "
            f"font-family: Consolas; font-size: {fs(theme_tokens.FONT['base'])}px;")
        lay.addWidget(self._int_report, 1)

        self._int_stat = QLabel(chr(23601) + chr(32490) + chr(65292) + chr(28857) + chr(20987) + chr(21047) + chr(26032) + chr(25353) + chr(38062) + chr(24320) + chr(22987) + chr(26816) + chr(26597))
        self._int_stat.setStyleSheet(
            f"color: {self._palette['muted']}; "
            f"font-size: {fs(theme_tokens.FONT['base'])}px;")
        lay.addWidget(self._int_stat)

        self._stack.addWidget(tab)

    def _get_data_dir(self):
        saved = self._s.value('data_storage/work_dir', '')
        if saved and os.path.isdir(saved):
            return saved
        tdx_path = self._s.value('tdx_path', '')
        if tdx_path and os.path.isdir(tdx_path):
            return tdx_path
        default = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'market_data')
        return default

    def _auto_detect(self):
        self._setting_dates = True
        try:
            data_dir = self._get_data_dir()
            self._dir_edit.setText(data_dir)

            latest = self._cached_system_latest_date(data_dir) or self._scan_latest_date(data_dir)
            today = dt_mod.now().strftime('%Y%m%d')
            expected = self._expected_latest_trade_date()
            expected_qdate = QDate(int(expected[:4]), int(expected[4:6]), int(expected[6:8]))

            self._end_edit.setDate(expected_qdate)
            if latest:
                self._start_edit.setDate(QDate(int(latest[:4]), int(latest[4:6]), int(latest[6:8])))
                try:
                    ldt = datetime.strptime(latest, '%Y%m%d')
                    edt = datetime.strptime(expected, '%Y%m%d')
                    missing_days = max(0, (edt - ldt).days - 1)
                    if missing_days > 0:
                        self._smart_lbl.setText(
                            f"本地日线最新 {latest[:4]}-{latest[4:6]}-{latest[6:8]}，"
                            f"最新交易日 {expected[:4]}-{expected[4:6]}-{expected[6:8]}，"
                            f"预计需补充 {missing_days} 个交易日")
                    else:
                        self._smart_lbl.setText("日线数据已是最新交易日，无需补充")
                except Exception:
                    self._smart_lbl.setText(
                        f"本地日线最新 {latest[:4]}-{latest[4:6]}-{latest[6:8]}")
            else:
                self._start_edit.setDate(QDate.currentDate().addYears(-1))
                self._smart_lbl.setText("未检测到本地日线数据，将按所选范围补充")

            self._minute_end_edit.setDate(expected_qdate)
            minute_start = self._trade_day_back(expected, 22)
            self._minute_start_edit.setDate(
                QDate(int(minute_start[:4]), int(minute_start[4:6]), int(minute_start[6:8])))

            self._update_overview_local(latest, today)

        finally:
            self._setting_dates = False
        # 区间记忆优先：用户显式设置过区间时回填并保持区间模式（未被默认填充覆盖）
        self._restore_range_memory()
        self._update_range_ui()
    def _cached_system_latest_date(self, data_dir):
        """复用主窗口 _StatusWorker 后台算好的“数据日期”，避免 UI 线程重读 200 个 .day 文件。

        只在数据目录一致且已拿到形如 数据日期: YYYYMMDD 的有效值时使用；空/不匹配/
        尚未算完 → 返回空串，让调用方回退原来的 _scan_latest_date（不改变日期口径）。
        """
        try:
            mw_dir = str(getattr(self._mw, "_tdx_path", "") or "")
            if mw_dir and os.path.normpath(str(data_dir)) != os.path.normpath(mw_dir):
                return ""
            text = str(getattr(self._mw, "_system_status_text", "") or "")
            for line in text.splitlines():
                if line.strip().startswith("数据日期:"):
                    val = line.split(":", 1)[1].strip()
                    if len(val) == 8 and val.isdigit():
                        return val
        except Exception:
            pass
        return ""

    def _scan_latest_date(self, data_dir):
        latest = ''
        for mkt_sub in ['sh', 'sz']:
            lday = os.path.join(data_dir, 'vipdoc', mkt_sub, 'lday')
            if not os.path.isdir(lday):
                continue
            try:
                files = os.listdir(lday)[:200]
            except Exception:
                continue
            for fname in files:
                if not fname.endswith('.day'):
                    continue
                fpath = os.path.join(lday, fname)
                try:
                    with open(fpath, 'rb') as f:
                        f.seek(-32, 2)
                        buf = f.read(32)
                    d = str(struct.unpack('I', buf[:4])[0])
                    if d > latest:
                        latest = d
                except Exception:
                    continue
        return latest


    def _build_minute_tab(self):
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setSpacing(8)
        row = QHBoxLayout()
        self._minute_cb_1 = QCheckBox("1 分钟")
        self._minute_cb_1.setChecked(True)
        self._minute_cb_15 = QCheckBox("15 分钟")
        self._minute_cb_15.setChecked(True)
        row.addWidget(self._minute_cb_1)
        row.addWidget(self._minute_cb_15)
        row.addStretch()
        lay.addLayout(row)

        depth_row = QHBoxLayout()
        depth_row.addWidget(QLabel("历史深度(交易日):"))
        self._minute_depth_combo = QComboBox()
        self._minute_depth_combo.addItems(["1", "3", "5", "10", "22", "30"])
        self._minute_depth_combo.setCurrentText("22")
        depth_row.addWidget(self._minute_depth_combo)
        depth_row.addStretch()
        lay.addLayout(depth_row)

        # 下载范围：全市场 / 仅当前股票（目的：看某只股票历史分时不必拖全市场，省时间省资源）
        scope_row = QHBoxLayout()
        scope_row.addWidget(QLabel("下载范围:"))
        self._minute_scope_combo = QComboBox()
        self._minute_scope_combo.addItems(["全市场", "仅当前股票"])
        self._minute_scope_combo.setToolTip(
            "仅当前股票 = 右上角 K 线正在显示的股票；只补这一只，更快更省资源")
        scope_row.addWidget(self._minute_scope_combo)
        scope_row.addStretch()
        lay.addLayout(scope_row)

        self._minute_prog = QProgressBar()
        lay.addWidget(self._minute_prog)
        self._minute_btn = QPushButton("开始下载")
        self._minute_btn.clicked.connect(self._start_minute_download)
        lay.addWidget(self._minute_btn)
        self._minute_log_edit = QTextEdit()
        self._minute_log_edit.setReadOnly(True)
        lay.addWidget(self._minute_log_edit)
        self._stack.addWidget(tab)

    def _start_minute_download(self):
        tw = getattr(self, "_tushare_worker", None)
        if tw is not None and tw.isRunning():
            QMessageBox.warning(self, "提示", "Tushare 临时补历史正在运行，请先点「停止」。")
            return
        periods = []
        if self._minute_cb_1.isChecked():
            periods.append(1)
        if self._minute_cb_15.isChecked():
            periods.append(15)
        if not periods:
            QMessageBox.warning(self, "提示", "请至少选择一个周期")
            return
        start_date = self._minute_start_edit.date().toString("yyyyMMdd")
        end_date = self._minute_end_edit.date().toString("yyyyMMdd")
        if start_date > end_date:
            QMessageBox.warning(self, "提示", "分钟线起始日期不能晚于终止日期")
            return
        # 仅当前股票：只把当前 K 线股票传给原 MinuteDownloadWorker（断点机制不变）
        stock_list = None
        if getattr(self, "_minute_scope_combo", None) is not None and \
                self._minute_scope_combo.currentText() == "仅当前股票":
            code = str(getattr(getattr(self._mw, "_kline", None), "_code", "") or "").strip()
            if not code:
                QMessageBox.warning(self, "提示", "当前没有选中的 K 线股票，请先选择一只股票")
                return
            # MinuteDownloader.download 的 stock_list 要求 (code, market) 二元组；
            # 只传字符串会在 "for code, mkt in queue" 处解包失败（审查发现的 bug）。
            from engine.minute_downloader import _market_sub
            stock_list = [(code, _market_sub(code))]
        # 手动分钟下载优先：先停掉主窗口的历史分时自动小补数（它故意不占全市场下载锁）
        try:
            _abort_auto = getattr(self._mw, "_abort_auto_intraday_minute", None)
            if callable(_abort_auto):
                _abort_auto()
        except Exception:
            pass
        self._minute_btn.setEnabled(False)
        self._minute_stop_btn.setEnabled(True)
        self._minute_worker = MinuteDownloadWorker(
            self._get_data_dir(), periods, start_date=start_date, end_date=end_date,
            stock_list=stock_list)
        self._minute_chunk = (0, 0)     # (当前块, 总块数)；0 表示未分块
        self._minute_worker.sig_progress.connect(self._on_minute_progress)
        self._minute_worker.sig_log.connect(self._on_minute_log)
        self._minute_worker.sig_finished.connect(self._on_minute_finished)
        self._minute_worker.sig_chunk.connect(self._on_minute_chunk)
        self._minute_worker.start()

    def _stop_minute_download(self):
        worker = getattr(self, "_minute_worker", None)
        if worker is not None:
            worker.abort()
        tw = getattr(self, "_tushare_worker", None)
        if tw is not None and tw.isRunning():
            tw.abort()

    def _start_newtruview_backfill(self):
        """临时用 NewTruView 的 /market/minute 补 2021-11-23 起的 1 分钟旧数据。"""
        token = self._ts_token_edit.text().strip()
        if not token:
            QMessageBox.warning(self, "提示", "请先粘贴 tuaremax 访问凭证（临时，不保存）。")
            return
        tw = getattr(self, "_tushare_worker", None)
        if tw is not None and tw.isRunning():
            QMessageBox.warning(self, "提示", "临时补历史正在运行，请先停止。")
            return
        mw_worker = getattr(self, "_minute_worker", None)
        if mw_worker is not None and getattr(mw_worker, "isRunning", lambda: False)():
            QMessageBox.warning(self, "提示", "普通分钟下载正在运行，请先停止/等待完成。")
            return
        start = self._minute_start_edit.date().toString("yyyyMMdd")
        end = self._minute_end_edit.date().toString("yyyyMMdd")
        if start > end:
            QMessageBox.warning(self, "提示", "分钟线起始日期不能晚于终止日期。")
            return
        data_dir = self._get_data_dir()
        stocks = None
        if self._ts_only_cur_chk.isChecked():
            code = str(getattr(getattr(self._mw, "_kline", None), "_code", "") or "").strip()
            if not code:
                QMessageBox.warning(self, "提示", "当前没有选中的 K 线股票，请先选择一只股票。")
                return
            from engine.minute_downloader import _market_sub
            stocks = [(code, _market_sub(code))]
        else:
            from engine.minute_downloader import _is_a_share as _is_a
            from engine.newtruview_minute import local_stock_queue
            stocks = local_stock_queue(data_dir)
            if not stocks:
                QMessageBox.warning(self, "提示", "本地没有可补的股票日线文件。")
                return
        try:
            from engine.tuaremax_minute import _reverse_month_ranges, TuaremaxMinuteWorker
            chunks = len(list(_reverse_month_ranges(start, end)))
            req_est = len(stocks) * chunks
            if req_est > 1000:
                ans = QMessageBox.question(
                    self, "确认临时补历史",
                    f"将处理 {len(stocks)} 只股票，预计约 {req_est} 次接口请求。\n"
                    "试用卡每分钟限 120 次、单接口每日约 15000 次；全市场大范围可能跑不完，\n"
                    "建议先勾「仅当前股票」或缩小日期范围。\n\n继续吗？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if ans != QMessageBox.Yes:
                    return
            w = TuaremaxMinuteWorker(token, data_dir, start, end,
                                       stocks=stocks, parent=self)
        except Exception as e:
            QMessageBox.warning(self, "提示", f"无法启动临时补历史: {e}")
            return
        self._tushare_worker = w
        self._ts_worker = w
        w.sig_log.connect(self._on_newtruview_log)
        w.sig_progress.connect(self._on_newtruview_progress)
        w.sig_finished.connect(self._on_newtruview_finished)
        self._ts_btn.setEnabled(False)
        self._minute_stop_btn.setEnabled(True)
        self._minute_prog.setRange(0, max(1, len(stocks)))
        self._minute_prog.setValue(0)
        self._minute_prog.setFormat("Tushare 临时补旧 0 / %m")
        self._minute_log_edit.setVisible(True)
        self._ts_token_edit.clear()      # 不把 token 留在内存/界面之外
        self._ts_hint_lbl.setText("正在临时补历史 1 分钟；Token 已转入本次任务，不保存。")
        w.start()

    def _on_newtruview_log(self, msg):
        self._minute_log_edit.append(str(msg))

    def _on_newtruview_progress(self, cur, total):
        self._minute_prog.setRange(0, max(total, 1))
        self._minute_prog.setValue(cur)
        self._minute_prog.setFormat("Tushare 临时补旧 %v / %m")

    def _on_newtruview_finished(self, result):
        w = self.sender()
        result = result or {}
        self._ts_btn.setEnabled(True)
        self._minute_stop_btn.setEnabled(False)
        try:
            if w is not None:
                w.deleteLater()
        except Exception:
            pass
        self._tushare_worker = None
        self._ts_worker = None
        self._ts_hint_lbl.setText(
            "临时补旧结束：新增 %s 条，跳过已有 %s 条，失败 %s 只%s"
            % (result.get("added", 0), result.get("skipped", 0),
               result.get("failed", 0),
               "（已取消）" if result.get("cancelled") else ""))
        if result.get("error"):
            self._minute_log_edit.append("[Tushare临时] 异常: " + str(result["error"]))

    def _on_minute_log(self, msg):
        self._show_minute_log()
        self._minute_log_edit.append(msg)
        sb = self._minute_log_edit.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_minute_chunk(self, index, total, start, end):
        """自动分块开始：记录块号，进度条改成「第 i/N 块 · 总计 pct%」。"""
        self._minute_chunk = (int(index), int(total))

    def _on_minute_progress(self, cur, total):
        if cur < 0:
            # 连接阶段：与日线下载同一进度协议（负值表示连接中）
            self._minute_prog.setMaximum(100)
            self._minute_prog.setValue(-cur)
            self._minute_prog.setFormat('连接数据源...')
        elif total > 0:
            ch_i, ch_t = getattr(self, "_minute_chunk", (0, 0))
            if ch_t > 0:
                # 总进度 = 已完成块 + 当前块内比例；避免每块从 0 开始看不出整体
                pct = int(round(((ch_i - 1) * 100.0 + 100.0 * cur / max(total, 1))))
                pct = max(0, min(100, pct))
                self._minute_prog.setMaximum(100)
                self._minute_prog.setValue(pct)
                self._minute_prog.setFormat(f'第 {ch_i}/{ch_t} 块 · 总计 {pct}%')
            else:
                self._minute_prog.setMaximum(total)
                self._minute_prog.setValue(cur)
                self._minute_prog.setFormat(f'{cur} / {total}')
        else:
            self._minute_prog.setMaximum(1)
            self._minute_prog.setValue(0)
            self._minute_prog.setFormat('准备中...')

    def _on_minute_finished(self, result):
        # 结束即释放主窗口 bulk 登记（只清自身的 worker，避免清掉新任务）
        try:
            w = self.sender()
            if w is None or w is getattr(self, "_minute_worker", None):
                self._minute_worker = None
        except Exception:
            pass
        self._minute_btn.setEnabled(True)
        self._minute_stop_btn.setEnabled(False)
        result = result or {}
        failed_total = 0
        for period, st in result.get("periods", {}).items():
            cov = st.get("coverage") or {}
            failed_total += int(st.get("failed", 0))
            self._minute_log_edit.append(
                f"[分钟] {period}分: 成功 {st['success']} 跳过 {st['skipped']} 失败 {st['failed']} 无数据 {st['no_data']}"
                f" | 覆盖 {cov.get('min_date', '?')} ~ {cov.get('max_date', '?')}")
        if result.get("error"):
            self._minute_log_edit.append(f"[分钟] 异常: {result['error']}")
        if hasattr(self, "_minute_card"):
            if result.get("error") or failed_total > 0:
                self._minute_card.set_light("red")
            else:
                self._minute_card.set_light("green")
            self._ov_minute_lbl.setText(
                "分钟线下载完成" if not result.get("error") else "分钟线下载异常")

    def _start_download(self):
        data_dir = self._dir_edit.text()
        if not data_dir or not os.path.isdir(data_dir):
            QMessageBox.warning(self, chr(25552) + chr(31034), chr(35831) + chr(20808) + chr(36873) + chr(25321) + chr(26377) + chr(25928) + chr(30340) + chr(25968) + chr(25454) + chr(30446) + chr(24405))
            return

        self._do_download()

    def _precheck_before_download(self, data_dir):
        """下载前完整性预检（后台 IntegrityWorker）：skip 提示；repair 先修再下；其余直接下。"""
        self._show_dl_log()
        self._dl_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._dl_prog.setVisible(True)
        self._dl_prog.setMaximum(1)
        self._dl_prog.setValue(0)
        self._dl_prog.setFormat('完整性预检...')
        self._pending_dl_after_repair = False
        cached = self._cached_precheck_report(data_dir)
        if cached is not None:
            self._dl_log.append('[预检] 复用上次完整性审查快照（本地数据未变化）')
            self._on_precheck_finished(cached)
            return
        self._dl_log.append('[预检] 正在检查数据完整性（全量扫描）...')
        self._precheck_worker = IntegrityWorker(
            data_dir, self, minute_periods=minute_periods_setting())
        self._wire_safe_error(self._precheck_worker)
        self._precheck_worker.sig_progress.connect(self._on_precheck_progress)
        self._precheck_worker.sig_log.connect(self._on_dl_log)
        self._precheck_worker.sig_finished.connect(self._on_precheck_finished)
        self._precheck_worker.start()

    def _cached_precheck_report(self, data_dir):
        """读取健康台账中的 full 审查快照（指纹未变时）。"""
        try:
            from engine.data_health import cached_audit_report
            return cached_audit_report(data_dir, require_full=True)
        except Exception:
            return None

    def _on_precheck_progress(self, cur, total, _code=None):
        self._dl_prog.setMaximum(max(total, 1))
        self._dl_prog.setValue(cur)
        self._dl_prog.setFormat('完整性预检 %v / %m')

    def _on_precheck_finished(self, report):
        self._dl_btn.setEnabled(True)
        self._dl_prog.setVisible(False)
        if report is None:
            self._dl_log.append('[预检] 检查失败，跳过预检直接下载')
            self._do_download()
            return
        self._last_int_report = report
        data_dir = self._dir_edit.text()
        try:
            ie = IntegrityEngine(data_dir)
            dec = ie.decide_download(
                report, target_date=datetime.now().strftime('%Y%m%d'))
        except Exception as e:
            self._dl_log.append(f'[预检] 决策失败，直接下载: {e}')
            self._do_download()
            return
        action = dec["action"]
        reasons = '；'.join(dec.get("reasons", []))
        self._dl_log.append(f'[预检] 决策: {action}（{reasons}）')
        if action == "skip":
            QMessageBox.information(self, chr(19979) + chr(36733), '数据已完整，无需下载')
            if hasattr(self, "_ov_status"):
                self._ov_status.setText("日线已完整")
            self._finish_maintenance()
            return
        if action == "repair":
            plan = ie.build_repair_plan(report)
            if plan.get("total_stocks", 0) > 0:
                self._dl_log.append(
                    f'[预检] 发现 {plan["total_stocks"]} 项需修复，先修复再下载...')
                self._pending_dl_after_repair = True
                self._dl_btn.setEnabled(False)
                self._repair_worker = RepairWorker(data_dir, plan)
                self._repair_worker.sig_progress.connect(self._on_precheck_progress)
                self._repair_worker.sig_log.connect(self._on_dl_log)
                self._repair_worker.sig_finished.connect(self._on_precheck_repair_finished)
                self._repair_worker.start()
                return
        self._do_download()

    def _on_precheck_repair_finished(self, ok, msg):
        self._dl_log.append(f'[预检] 修复{"完成" if ok else "有失败项"}: {msg}')
        self._pending_dl_after_repair = False
        self._dl_btn.setEnabled(True)
        self._do_download()

    def _do_download(self):
        self._show_dl_log()
        data_dir = self._dir_edit.text()
        if not data_dir or not os.path.isdir(data_dir):
            QMessageBox.warning(self, chr(25552) + chr(31034), chr(35831) + chr(20808) + chr(36873) + chr(25321) + chr(26377) + chr(25928) + chr(30340) + chr(25968) + chr(25454) + chr(30446) + chr(24405))
            return

        start = self._start_edit.date().toString('yyyyMMdd')
        end = self._end_edit.date().toString('yyyyMMdd')
        range_mode = self._range_mode_daily()
        if range_mode:
            problem = self._range_problem(start, end)
            if problem:
                QMessageBox.warning(self, chr(25552) + chr(31034), "日线区间：" + problem)
                return
        if self._range_mode_minute():
            m_start, m_end = self._minute_range()
            problem = self._range_problem(m_start, m_end)
            if problem:
                QMessageBox.warning(self, chr(25552) + chr(31034), "分钟线区间：" + problem)
                return

        self._dl_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._dl_prog.setVisible(True)
        self._dl_prog.setMaximum(1)
        self._dl_prog.setValue(0)
        if range_mode:
            self._dl_prog.setFormat('区间补全 ' + self._range_summary())
        else:
            self._dl_prog.setFormat('扫描本地数据...')
        self._dl_log.clear()
        if range_mode:
            self._dl_log.append('[区间补全] 区间: ' + self._range_summary()
                                + '（日线按起点补历史，含尾部缺口）')
        else:
            self._dl_log.append('[智能补全] 正在扫描本地数据...')
        prefix = '[区间补全] ' if range_mode else '[智能补全] '
        self._dl_log.append(prefix + '数据目录: ' + data_dir)
        self._dl_log.append(prefix + '数据源: ' + ' -> '.join(
            source_order_for(get_setting(self._s, "data_source"))))

        self._worker = DownloadWorker(
            data_dir,
            mode='range' if range_mode else 'smart',
            start_date=start,
            end_date=end,
            source_order=source_order_for(get_setting(self._s, "data_source")),
        )
        if getattr(self, "_defer_audit_after_minute", False):
            self._worker.audit_after_minute = True
        self._worker.sig_scan_done.connect(self._on_scan_done)
        self._worker.sig_progress.connect(self._on_dl_progress)
        self._worker.sig_log.connect(self._on_dl_log)
        self._worker.sig_finished.connect(self._on_dl_finished)
        # bridge download logs to main window
        if self._on_log:
            self._worker.sig_log.connect(lambda m: self._on_log("[下载] " + m))
        self._worker.finished.connect(self._on_download_thread_finished)
        self._worker.start()

    def _on_scan_done(self, info):
        total = info.get('total', 0)
        behind = info.get('behind', 0)
        latest = info.get('latest', '')
        target = info.get('target', '')

        def fmt_date(d):
            if not d or d == '无数据':
                return d
            return d[:4] + '-' + d[4:6] + '-' + d[6:]

        self._dl_log.append('=' * 52)
        self._dl_log.append('  数据完整性扫描结果')
        self._dl_log.append('-' * 52)
        if total > 0:
            self._dl_log.append(f'  本地已有:  {total} 只 (最新至 {fmt_date(latest)})')
        else:
            self._dl_log.append('  本地数据:  无')
        if behind > 0:
            self._dl_log.append(f'  需补全:    {behind} 只 (目标 {fmt_date(target)})')
        elif total > 0:
            self._dl_log.append('  数据已完整，无需下载！')
        self._dl_log.append('=' * 52)
        if getattr(self, "_maintenance_mode", False):
            self._set_maintenance_stage("本地扫描完成 - 开始下载补全")

    def closeEvent(self, event):
        """关闭对话框时，下载不中断，信号转到主窗口日志。"""
        tw = getattr(self, "_tushare_worker", None)
        if tw is not None and tw.isRunning():
            QMessageBox.information(self, "正在补历史", "NewTruView 临时补历史还在运行，请先点「停止」再关闭。")
            event.ignore()
            return
        self._save_size()
        minute_worker = getattr(self, "_minute_worker", None)
        if minute_worker is not None and minute_worker.isRunning():
            # 与日线下载一致：断开对话框信号，转入主窗口后台日志
            for sig in (minute_worker.sig_progress, minute_worker.sig_log,
                        minute_worker.sig_finished,
                        getattr(minute_worker, "sig_error", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            if hasattr(self._mw, "_log"):
                def _bg_minute_progress(c, t):
                    line = progress_log_line("分钟", c, t)
                    if line:
                        self._mw._log(line)
                minute_worker.sig_progress.connect(_bg_minute_progress)
                minute_worker.sig_log.connect(lambda m: self._mw._log(m))
                minute_worker.sig_finished.connect(
                    lambda r: self._mw._log(_format_minute_finished(r)))
            # 真实主窗口有 _minute_jobs["bulk"]，引用本来就在那里，不需要转移/清空；
            # FakeMW/旧调用没有登记处，保留旧式“转后台”兼容路径。
            if not callable(getattr(self._mw, "minute_job", None)):
                self._mw._bg_minute_downloader = minute_worker
                self._minute_worker = None
            self._mw._log("[分钟] 对话框已关闭，分钟线下载在后台继续...")
        dedupe_worker = getattr(self, "_dedupe_worker", None)
        if dedupe_worker is not None and dedupe_worker.isRunning():
            for sig in (dedupe_worker.sig_log, dedupe_worker.sig_finished,
                        getattr(dedupe_worker, "sig_error", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            if hasattr(self._mw, "_log"):
                dedupe_worker.sig_log.connect(lambda m: self._mw._log(m))
                dedupe_worker.sig_finished.connect(
                    lambda r: self._mw._log(_format_dedupe_finished(r)))
            self._mw._bg_dedupe_worker = dedupe_worker
            self._dedupe_worker = None
            if hasattr(self._mw, "_track_task"):
                self._mw._track_task(
                    "重复数据清理", kind="general",
                    weight=2, thread=dedupe_worker)
            self._mw._log("[数据] 对话框已关闭，重复数据清理在后台继续...")
        factor_worker = getattr(self, "_factor_worker", None)
        if factor_worker is not None and factor_worker.isRunning():
            for sig in (factor_worker.sig_progress, factor_worker.sig_log,
                        factor_worker.sig_finished,
                        getattr(factor_worker, "sig_error", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            if hasattr(self._mw, "_log"):
                factor_worker.sig_log.connect(lambda m: self._mw._log(m))
                factor_worker.sig_finished.connect(
                    lambda r: self._mw._log(
                        "[复权因子] 后台缓存结束: 成功 %s 失败 %s" % (
                            r.get("downloaded", 0), r.get("failed", 0))))
            self._mw._bg_factor_worker = factor_worker
            if hasattr(self._mw, "_track_task"):
                self._mw._track_task(
                    "复权因子缓存", kind="general", weight=2, thread=factor_worker)
            self._factor_worker = None
            self._mw._log("[复权因子] 对话框已关闭，复权因子缓存继续后台运行...")
        holiday_worker = getattr(self, "_holiday_worker", None)
        if holiday_worker is not None and holiday_worker.isRunning():
            for sig in (holiday_worker.sig_log, holiday_worker.sig_finished,
                        getattr(holiday_worker, "sig_error", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            if hasattr(self._mw, "_log"):
                holiday_worker.sig_log.connect(lambda m: self._mw._log(m))
                holiday_worker.sig_finished.connect(
                    lambda r: self._mw._log("[节假日校准] 后台校准结束"))
            self._mw._bg_holiday_worker = holiday_worker
            if hasattr(self._mw, "_track_task"):
                self._mw._track_task(
                    "节假日校准", kind="holiday", weight=1, thread=holiday_worker)
            self._holiday_worker = None
            self._mw._log("[节假日校准] 对话框已关闭，节假日校准继续后台运行...")
        if self._worker and self._worker.isRunning():
            try:
                self._worker.finished.disconnect(self._on_download_thread_finished)
            except TypeError:
                pass
            # 断开对话框信号
            self._worker.sig_scan_done.disconnect()
            self._worker.sig_progress.disconnect()
            self._worker.sig_log.disconnect()
            self._worker.sig_finished.disconnect()
            # 转到主窗口日志
            if hasattr(self._mw, '_log'):
                def _bg_progress(c, t, code):
                    line = progress_log_line("下载", c, t)
                    if line:
                        self._mw._log(line)
                self._worker.sig_progress.connect(_bg_progress)
                self._worker.sig_log.connect(lambda m: self._mw._log(m))
                self._worker.sig_finished.connect(
                    lambda r: self._mw._log(
                        f"[下载] 完成 ({r.get('mode', '?')})" +
                        (f", 成功: {r.get('downloaded', 0)}" if r.get('downloaded', 0) >= 0 else "") +
                        (f", 失败: {r.get('failed', 0)}" if r.get('failed', 0) else "")
                    ))
                # 日线后台完成后自动触发分钟线（开关开启时；finished 确保下载锁已释放）
            if hasattr(self._mw, "_notify_post_download"):
                _r_start, _r_end = (self._minute_range() if self._range_mode_minute()
                                    else ("", ""))
                self._worker.finished.connect(
                    lambda _s=_r_start, _e=_r_end: self._mw._notify_post_download(
                        "data_dialog_bg", start_minute=True,
                        audit_after=bool(getattr(self, "_defer_audit_after_minute", False)),
                        minute_start=_s, minute_end=_e))
            # 转移 worker 所有权，防止 GC
            self._mw._bg_downloader = self._worker
            self._worker = None
            self._mw._log("[下载] 对话框已关闭，下载在后台继续...")
        # 修复/完整性扫描 worker 同样转入主窗口后台（防 QThread 销毁崩溃，G7）
        for attr in ("_repair_worker", "_int_worker", "_int_worker2", "_precheck_worker",
                     "_daily_check_worker", "_minute_check_worker"):
            w = getattr(self, attr, None)
            if w is None or not w.isRunning():
                continue
            for sig in (w.sig_progress, w.sig_log, w.sig_finished,
                        getattr(w, "sig_error", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            if hasattr(self._mw, "_log"):
                w.sig_log.connect(lambda m: self._mw._log(m))
                if attr == "_repair_worker":
                    w.sig_finished.connect(
                        lambda ok, msg: self._mw._log(f"[修复] 结束: {msg}"))
                else:
                    w.sig_finished.connect(
                        lambda r: self._mw._log("[完整性] 后台扫描已结束"))
            self._mw._bg_repair_worker = w
            if hasattr(self._mw, "_track_task"):
                if self._mw._track_task("完整性修复", kind="repair", weight=2, thread=w) is None:
                    self._mw._log("[修复] 已有重任务在运行，本次修复转入未跟踪后台")
            setattr(self, attr, None)
        super().closeEvent(event)

    def _stop_download(self):
        if self._worker:
            self._worker.abort()

    def _on_dl_progress(self, cur, total, code):
        if cur < 0:
            # 连接阶段：显示连接进度
            self._dl_prog.setMaximum(100)
            self._dl_prog.setValue(-cur)
            self._dl_prog.setFormat('连接数据源...')
        elif total > 0:
            self._dl_prog.setMaximum(total)
            self._dl_prog.setValue(cur)
            self._dl_prog.setFormat(f'{cur} / {total}')
        else:
            self._dl_prog.setMaximum(1)
            self._dl_prog.setValue(0)
            self._dl_prog.setFormat('准备中...')

    def _on_dl_log(self, msg):
        self._show_dl_log()
        self._dl_log.append(msg)
        sb = self._dl_log.verticalScrollBar()
        sb.setValue(sb.maximum())
        if getattr(self, "_maintenance_mode", False):
            if "正在缓存复权因子" in msg:
                self._set_maintenance_stage("缓存复权因子")
            elif "下载完成，开始完整性审查与去重" in msg:
                self._set_maintenance_stage("完整性审查与去重")
            elif "审查完成" in msg:
                self._set_maintenance_stage("审查完成")

    def _on_dl_finished(self, result):
        self._maintenance_busy = False
        if getattr(self, "_maintenance_mode", False):
            note = getattr(self._mw, "_note_maint_daily", None)
            if callable(note):
                try:
                    note(result)
                except Exception:
                    pass
        try:
            self._maintain_btn.setEnabled(True)
        except Exception:
            pass
        self._dl_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)

        mode = result.get("mode", "")

        if mode == "busy":
            self._dl_log.append('')
            self._dl_log.append('[下载] 已有下载在进行，本次跳过')
            self._auto_detect()
            if getattr(self, "_maintenance_mode", False):
                self._set_maintenance_stage("已有下载在进行")
            return

        if mode == "skip":
            self._dl_log.append('')
            if self._range_mode():
                self._dl_log.append('[区间补全] 区间已完整，无需补齐')
            else:
                self._dl_log.append('[智能补全] 所有数据已是最新，无需下载')
            self._auto_detect()
            if getattr(self, "_maintenance_mode", False):
                self._set_maintenance_stage("本地数据已最新")
            return

        if result.get('failed', 0) < 0:
            self._dl_log.append('')
            self._dl_log.append('[错误] 下载失败，请检查数据源连接')
            self._auto_detect()
            if getattr(self, "_maintenance_mode", False):
                self._set_maintenance_stage("下载失败 - 请检查数据源连接")
            return

        d = result.get('downloaded', 0)
        s = result.get('skipped', 0)
        f = result.get('failed', 0)
        scan = result.get('scan', {})

        mode_labels = {"full": chr(20840) + chr(37327) + chr(19979) + chr(36733), "incremental": chr(22686) + chr(37327) + chr(34917) + chr(20840), "range": chr(21306) + chr(38388) + chr(34917) + chr(20840)}
        mode_label = mode_labels.get(mode, mode)

        self._dl_log.append('')
        self._dl_log.append(chr(61) * 45)
        self._dl_log.append('  ' + chr(19979) + chr(36733) + chr(20219) + chr(21153) + chr(23436) + chr(25104) + chr(32) + chr(40) + mode_label + chr(41))
        self._dl_log.append('  ' + chr(45) * 38)
        if d >= 0:
            self._dl_log.append('  ' + chr(19979) + chr(36733) + chr(58) + chr(32) + str(d) + chr(32) + chr(40) + chr(25104) + chr(21151) + chr(41))
        else:
            self._dl_log.append('  ' + chr(19979) + chr(36733) + chr(58) + chr(32) + chr(23436) + chr(25104) + chr(32) + chr(40) + chr(25104) + chr(21151) + chr(41))
        self._dl_log.append('  ' + chr(36339) + chr(36807) + chr(58) + chr(32) + str(s) + chr(32) + chr(40) + chr(24050) + chr(26377) + chr(25968) + chr(25454) + chr(41))
        self._dl_log.append('  ' + chr(22833) + chr(36133) + chr(58) + chr(32) + str(f))
        if scan:
            tgt = scan.get("target", "?")
            if len(tgt) == 8:
                tgt = tgt[:4] + chr(45) + tgt[4:6] + chr(45) + tgt[6:]
            self._dl_log.append('  ' + chr(30446) + chr(26631) + chr(58) + chr(32) + chr(32) + tgt)
        self._dl_log.append(chr(61) * 45)

        # ── 复权因子缓存结果 ──
        xdxr = result.get("xdxr")
        if xdxr:
            xd = xdxr.get("downloaded", 0)
            xs = xdxr.get("skipped", 0)
            xf = xdxr.get("failed", 0)
            self._dl_log.append("")
            self._dl_log.append(chr(61) * 45)
            self._dl_log.append("  " + chr(22797) + chr(26435) + chr(22240) + chr(23376) + chr(32531) + chr(23384))
            self._dl_log.append("  " + chr(45) * 38)
            self._dl_log.append(f"  {chr(19979)}{chr(36733)}: {xd} {chr(40)}{chr(25104)}{chr(21151)}{chr(41)}")
            self._dl_log.append(f"  {chr(36339)}{chr(36807)}: {xs} {chr(40)}{chr(24050)}{chr(26377)}{chr(32531)}{chr(23384)}{chr(41)}")
            self._dl_log.append(f"  {chr(22833)}{chr(36133)}: {xf}")
            self._dl_log.append(chr(61) * 45)

        self._auto_detect()
        if hasattr(self._mw, "_notify_post_download"):
            self._mw._notify_post_download("data_dialog")
        audit = result.get("audit") or {}
        dedupe = audit.get("dedupe") or {}
        self._update_overview_dedupe(dedupe)
        if getattr(self, "_maintenance_mode", False):
            self._set_maintenance_stage("日线维护完成", busy=False)

    def _refresh_integrity(self):
        data_dir = self._dir_edit.text()
        if not data_dir or not os.path.isdir(data_dir):
            self._int_report.setText("NOT FOUND valid data dir")
            return

        self._int_btn.setEnabled(False)
        self._int_repair_btn.setEnabled(False)
        if hasattr(self, "_ov_int_btn"):
            self._ov_int_btn.setEnabled(False)
        self._int_report.clear()
        self._int_prog.setVisible(True)
        self._int_stat.setText("SCANNING...")

        self._int_worker = IntegrityWorker(
            data_dir, self, minute_periods=minute_periods_setting())
        self._wire_safe_error(self._int_worker)
        self._int_worker.sig_progress.connect(self._on_int_progress)
        self._int_worker.sig_log.connect(self._on_int_log)
        self._int_worker.sig_finished.connect(self._on_int_finished)
        self._int_worker.start()

    def _wire_safe_error(self, w):
        """连接 SafeWorker 未捕获异常信号到报告区/状态行。"""
        sig = getattr(w, "sig_error", None)
        if sig is not None:
            sig.connect(self._on_worker_error)

    def _on_worker_error(self, msg):
        if hasattr(self, "_dl_log"):
            self._dl_log.append(f"[任务异常] {msg}")
        if hasattr(self, "_minute_log_edit"):
            self._minute_log_edit.append(f"[任务异常] {msg}")
        if hasattr(self, "_ov_status"):
            self._ov_status.setText(f"任务异常: {msg}")

    def _on_int_progress(self, cur, total, _code=None):
        self._int_prog.setMaximum(total)
        self._int_prog.setValue(cur)

    def _on_int_log(self, msg):
        self._int_report.append(msg)
        sb = self._int_report.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_int_finished(self, report):
        self._int_btn.setEnabled(True)
        if hasattr(self, "_ov_int_btn"):
            self._ov_int_btn.setEnabled(True)
        self._int_prog.setVisible(False)
        if report is None:
            self._int_stat.setText("SCAN ERROR")
            return
        self._last_int_report = report
        gaps = report.gaps
        corrupt = report.corrupted
        total = report.total_files
        ok = report.total_ok
        # 全市场异常日 + 分钟线检查结果展示
        mm = report.market_missing_days
        if mm:
            self._int_report.append(f"[全市场] 缺失日: {', '.join(mm)}")
        minute = getattr(report, "minute", None) or {}
        mparts = []
        minute_has_issues = False
        for period, st in sorted((minute.get("periods") or {}).items()):
            gap_cnt = sum(len(v) for v in (st.get("gap_days") or {}).values())
            mparts.append(
                f"{period}分: 检查{st.get('checked', 0)} "
                f"缺{len(st.get('missing_codes', []))} 缺口{gap_cnt}")
            if st.get("missing_codes") or st.get("gap_days"):
                minute_has_issues = True
        if mparts:
            self._int_report.append("[分钟线] " + " | ".join(mparts))
        has_issues = gaps > 0 or corrupt > 0 or minute_has_issues or bool(mm)
        self._int_repair_btn.setEnabled(has_issues)
        stat = f"STOCKS: {total}  OK: {ok}  GAPS: {gaps}  CORRUPT: {corrupt}"
        self._int_stat.setText(stat)
        self._update_overview_audit(report)

    def _update_overview_audit(self, report):
        """更新概览页的完整性结论与分钟线状态卡。"""
        if report is None:
            return
        minute = getattr(report, "minute", None) or {}
        m_gap = 0
        mparts = []
        for period, st in sorted((minute.get("periods") or {}).items()):
            missing = len(st.get("missing_codes", []))
            gaps = sum(len(v) for v in (st.get("gap_days") or {}).values())
            m_gap += gaps
            mparts.append(f"{period}分 检查{st.get('checked', 0)} 缺{missing} 缺口{gaps}")
        if hasattr(self, "_ov_audit_lbl"):
            cov = getattr(report, "universe", None)
            cov_txt = ""
            if cov:
                cov_txt = " | 覆盖 %.1f%%" % float(cov.get("coverage_pct", 0) or 0)
            self._ov_audit_lbl.setText(
                "完整性: 文件 %d | 正常 %d | 断档 %d | 损坏 %d | 缺失 %d | 分钟线缺口 %d%s" % (
                    report.total_files, report.total_ok, report.gaps,
                    report.corrupted, report.missing, m_gap, cov_txt))
        if hasattr(self, "_ov_minute_lbl"):
            if mparts:
                self._ov_minute_lbl.setText("分钟线: " + " | ".join(mparts))
            else:
                self._ov_minute_lbl.setText("分钟线: 未检查")

    def _start_repair(self):
        if not hasattr(self, '_last_int_report') or self._last_int_report is None:
            return
        report = self._last_int_report
        if report.affected_stocks == 0:
            self._int_report.append("Nothing to repair")
            return

        self._int_repair_btn.setEnabled(False)
        self._int_report.append("")
        self._int_report.append("=" * 50)
        self._int_report.append("  START REPAIR: " + str(report.affected_stocks) + " stocks")
        self._int_report.append("-" * 50)

        data_dir = self._dir_edit.text()

        # Build repair plan from integrity report
        ie = IntegrityEngine(data_dir)
        plan = ie.build_repair_plan(report)

        self._int_prog.setVisible(True)
        self._int_prog.setMaximum(1)
        self._int_prog.setValue(0)

        # Use RepairWorker (runs IntegrityEngine.repair in background)
        self._repair_worker = RepairWorker(data_dir, plan)
        self._wire_safe_error(self._repair_worker)
        self._repair_worker.sig_progress.connect(self._on_int_progress)
        self._repair_worker.sig_log.connect(self._on_int_log)
        self._repair_worker.sig_finished.connect(self._on_repair_finished)
        self._repair_worker.start()

    def _on_repair_finished(self, ok, msg):
        self._int_prog.setVisible(False)
        if ok:
            self._int_report.append("[OK] " + msg)
        else:
            self._int_report.append("[ERR] " + msg)

        self._int_repair_btn.setEnabled(False)
        # Auto re-scan to verify
        data_dir = self._dir_edit.text()
        if data_dir and os.path.isdir(data_dir):
            self._int_report.append("")
            self._int_worker2 = IntegrityWorker(data_dir, self)
            self._wire_safe_error(self._int_worker2)
            self._int_worker2.sig_progress.connect(self._on_int_progress)
            self._int_worker2.sig_log.connect(self._on_int_log)
            self._int_worker2.sig_finished.connect(self._on_int_finished)
            self._int_worker2.start()
