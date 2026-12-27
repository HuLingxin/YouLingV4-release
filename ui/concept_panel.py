# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  概念板块追踪 · 实验模块 —— 【特殊备注：可回滚·概念追踪】
#  · 纯新增文件：作为 ui/emotion_panel.py 第 4 个页签「概念追踪」的页面内容
#  · 取数（官方 Fuyao / 本地行情 / 成分校核）一律在后台线程；读盘在 UI 线程
#    （单日文件毫秒级，且带页内缓存），绝不联网
#  · 回退 = 删本文件 + 删 engine/concept/ + 还原 ui/emotion_panel.py 的页签
#    详见 docs/plan-concept-tracker.md 第 8 节「删除范围」
# ═══════════════════════════════════════════════════════════════════════════
"""概念追踪页：等权涨跌幅折线图 + 全板块涨跌幅排行表。

口径（`docs/plan-concept-tracker.md`）：
- **当日排序与绘图走官方板块指数优先**（846 个板块 2 个请求实测 1.43s），取不到才退回
  等权自算（要先取全市场个股快照，4.6s）。等权自算值保留在 `equal_pct` 里当校核：
  两口径差值超阈值就打「成分疑似过期」——盘后定稿（`with_equal=True`）才算它，
  盘中快路径不算（省掉那 4.6s；实测官方指数与等权本来就逐位吻合）；
- 图上默认画「涨幅前 5 + 跌幅前 5」（两组可分别勾选、前 N 可改）；10 条线不够用
  `ui.theme._tokens.EMOTION_SERIES`（只有 9 色）→ 本页单独一套涨/跌色板；
- 表按当日涨跌幅降序排全板块（族可多选），列 = 板块/族/成分/当日/前 1~5 日/累计；
- 盘中值只写 `data/concept/intraday.json`，盘后定稿才进 `data/concept/days/`；
- 进页与每 2 分钟一轮都会自检 `days/` 断档（末尾少几天 / 中间有洞）→ 后台补历史
  （`service.heal_gaps`：官方快照补最近一个已收盘交易日，更早的缺口逐板块官方历史补）。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import QDate, QSize, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QAction, QCheckBox, QComboBox, QDateEdit, QHBoxLayout, QLabel, QMenu,
    QMessageBox, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem,
    QToolButton, QVBoxLayout, QWidget,
)

from engine import datasource_status
from engine import market_session
from engine.concept import compute as ccompute
from engine.concept import config as ccfg
from engine.concept import store as cstore
from ui import plot_settings
from ui.intraday_timer import IntradayRefresher
from ui.timeseries_plot import _EmotionPlot, _num
from ui.safe_worker import SafeWorker
from ui.theme import _tokens as theme_tokens
from ui.utils import disable_scroll_on_selectors, fs, scaled_size

# 范围下拉 → 回看的自然日数（0=全部，-1=自定义）——与 emotion_panel._RANGE_DAYS 同思路。
# 默认「2周」：用户第 5 条要的就是「最近两周（时间可调）的热门概念涨跌幅」。
_RANGE_DAYS = (("2周", 14), ("1月", 30), ("3月", 90), ("6月", 180),
               ("全部", 0), ("自定义", -1))
_DEFAULT_RANGE = "2周"
_TOP_N_ITEMS = ("3", "5", "10")
_TABLE_TAIL = 5          # 表里「前 k 日」最多展开几列，避免长区间把表撑成千列

# 设置持久化（data/settings.ini，与「数据源 Key」同一份 QSettings）：
# 键前缀 concept/ui/*；取值全部经 ui/plot_settings 校验，坏数据回落默认。
_UI_SECTION = "concept/ui"
_UI_SPEC = {
    "families": (list, []),          # 空 = 族全选
    "range": (str, _DEFAULT_RANGE),
    "custom_start": (str, ""),
    "custom_end": (str, ""),
    "topn": (str, "5"),
    "up": (bool, True),
    "down": (bool, True),
}

# 涨 5 档（红→金）/ 跌 5 档（绿→蓝）：与「红涨绿跌」直觉一致，深浅色下都能分辨。
# 刻意不复用 EMOTION_SERIES（只有 9 色，且语义是「因子分位」不是涨跌）。
UP_COLORS = ("#f85149", "#ff7b72", "#f0883e", "#db6d28", "#e3b341")
DOWN_COLORS = ("#2ea043", "#3fb950", "#39c5cf", "#58a6ff", "#1f6feb")


def _pct_text(value):
    """百分比文案：带符号两位小数；无值给「--」（与曲线断点口径一致）。"""
    v = _num(value)
    return "--" if v != v else "%+.2f" % v


def parse_date_selection(pick):
    """日历选中的日期列表 → (start, end)。

    单选某天 → (day, day)；点两个日期 / 拖选区间 → (min, max)；空 → ("", "")。
    """
    if not pick:
        return ("", "")
    pick = [str(p) for p in pick]
    if len(pick) == 1:
        return (pick[0], pick[0])
    return (min(pick), max(pick))


def _nice_range(values):
    """一组百分比 → 含 0、上下留余量、边界取整到可读刻度的纵轴量程。

    注意：入参里会有 None（板块当天没值），而 ``None == None`` 是真——必须先过 ``_num``
    转成 NaN 再判，否则 None 会混进 min/max 直接 TypeError（真机踩过一次）。
    """
    vals = []
    for raw in (values or ()):
        v = _num(raw)
        if v == v:
            vals.append(v)
    if not vals:
        return -1.0, 1.0
    lo = min(min(vals), 0.0)
    hi = max(max(vals), 0.0)
    pad = max(hi - lo, 0.5) * 0.12
    lo -= pad
    hi += pad
    span = hi - lo
    step = 20.0
    for limit, s in ((0.6, 0.1), (1.5, 0.2), (3.0, 0.5), (7.0, 1.0),
                     (16.0, 2.0), (40.0, 5.0), (100.0, 10.0)):
        if span <= limit:
            step = s
            break
    lo = math.floor(lo / step) * step
    hi = math.ceil(hi / step) * step
    if hi - lo < step:
        hi = lo + step
    return round(lo, 4), round(hi, 4)


class _Cell(QTableWidgetItem):
    """表格单元格：居中显示；给了 sort_key 就按数值排序。"""

    def __init__(self, text, sort_key=None):
        super().__init__(str(text))
        self.setTextAlignment(Qt.AlignCenter)
        self._k = sort_key

    def __lt__(self, other):
        k = getattr(other, "_k", None)
        if self._k is None or k is None:
            return super().__lt__(other)
        return self._k < k


def _pct_item(value):
    """百分比单元格：无值显示「--」且排序沉底（字符串排序会把 -10 排在 -2 前面）。"""
    v = _num(value)
    return _Cell(_pct_text(value), -1e9 if v != v else v)


def _text_item(text):
    return _Cell(text)


def _compound(values):
    """一串日涨跌幅(%) → 区间累计涨跌幅(%)；一个有效值都没有给 None。"""
    acc, seen = 1.0, 0
    for raw in (values or ()):
        v = _num(raw)
        if v != v:
            continue
        acc *= (1.0 + v / 100.0)
        seen += 1
    return None if not seen else (acc - 1.0) * 100.0


_CN_TZ = None       # Asia/Shanghai；缺 tzdata 时退化为固定 +08:00（见 _cn_tz）


def _cn_tz():
    """北京时间时区（Windows 缺 tzdata 时退回固定 +08:00）。"""
    global _CN_TZ
    if _CN_TZ is None:
        try:
            from zoneinfo import ZoneInfo
            _CN_TZ = ZoneInfo("Asia/Shanghai")
        except Exception:
            _CN_TZ = timezone(timedelta(hours=8))
    return _CN_TZ


def _to_cn(dt):
    """本机 naive 时间 → 北京时间（naive）。"""
    try:
        return dt.astimezone(_cn_tz()).replace(tzinfo=None)
    except Exception:
        return dt


def _now():
    """本页统一的时间口径：北京时间、naive。

    时段判据（09:30 / 15:05）与落盘日期都用它 —— 装机时区即使是 UTC，也不会把收盘
    定稿判成本地时间的早上、或把「采集 HH:MM:SS」显示成别的时区。
    """
    return _to_cn(datetime.now())


def _is_trade_day(now):
    """交易日判断（走 domain.calendar 的节假日日历；取不到日历时它自己降级为周一~周五）。"""
    try:
        from domain.calendar import is_trade_day
        return bool(is_trade_day(now))
    except Exception:
        return now.weekday() < 5


def _last_trade_close_dt(now):
    """非交易日：返回最近交易日的 15:30（用于补一次收盘定稿）；取不到返回 None。"""
    try:
        from domain.calendar import previous_trade_day
        d = previous_trade_day(now)
        return datetime(d.year, d.month, d.day, 15, 30)
    except Exception:
        # 降级：往前找最近的工作日
        try:
            cur = now - timedelta(days=1)
            while cur.weekday() >= 5:
                cur -= timedelta(days=1)
            return datetime(cur.year, cur.month, cur.day, 15, 30)
        except Exception:
            return None


def _gap_text(gap):
    """断档文案：≤3 天逐日列出，更多就报区间（信息栏只有一行，别被撑爆）。"""
    if len(gap) <= 3:
        return "缺 %d 个交易日：%s" % (len(gap), "、".join(gap))
    return "缺 %d 个交易日（%s~%s）" % (len(gap), gap[0], gap[-1])


def _brief(res):
    """把取数结果压成一行日志（不打印 rows，避免刷屏）。"""
    if not isinstance(res, dict):
        return str(res)
    keep = ("date", "source", "boards", "processed", "quoted_boards", "days", "gap",
            "official", "local", "failed", "total", "with_members", "changed")
    return " ".join("%s=%s" % (k, res[k]) for k in keep if k in res) or "ok"


_INFO_TIP = "「采集」= 官方接口返回这条数据的服务端时刻（不是行情快照时刻：收盘后它照样是当前时刻而值是收盘价）；「较上一轮变动 N/M」= 与上一轮相比，M 个可比板块里有 N 个的涨跌幅变了 —— 盘中若连续几轮都是 0/M，说明拿到的很可能不是实时值。"


def _caliber(source_label):
    """(长文案, 短文案)：数据源标识 → 当日是什么口径（图注/说明浮层用）。

    按标识判而不是写死，是因为 days/ 里每一天的口径可能不同：回填与新版定稿写的都是
    ``fuyao-index``（官方指数），旧版定稿写的是 ``fuyao-snapshot``（当时是等权自算）。
    """
    src = str(source_label or "")
    if "index" in src:
        return "官方板块指数涨跌幅", "官方指数"
    if "snapshot" in src or "realtime" in src:
        return "等权涨跌幅（成分股算术平均）", "等权"
    return "涨跌幅", "口径未知"


def _clock_text(vendor_ts_ms):
    """官方响应的服务端毫秒时间戳 → 「HH:MM:SS」；给不出就返回空串。"""
    try:
        sec = float(vendor_ts_ms) / 1000.0
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    try:
        return datetime.fromtimestamp(sec, _cn_tz()).strftime("%H:%M:%S")
    except (OSError, OverflowError, ValueError, AttributeError, TypeError):
        return ""


def _hhmmss(ts_text):
    """盘中快照里写入的本地时刻（``YYYY-MM-DD HH:MM:SS``）→ 「HH:MM:SS」。"""
    text = str(ts_text or "")
    return text[11:19] if len(text) >= 19 and text[10] == " " else ""


def _intraday_stamp_parts(meta):
    """信息栏的「采集 HH:MM:SS」与「较上一轮变动 N/M」两段（拿不到就给空表）。"""
    meta = meta or {}
    out = []
    stamp = _clock_text(meta.get("vendor_ts")) or _hhmmss(meta.get("ts"))
    if stamp:
        out.append("采集 %s" % stamp)
    changed = meta.get("changed")
    compared = int(meta.get("compared") or 0)
    if changed is not None and compared:
        out.append("较上一轮变动 %d/%d" % (int(changed), compared))
    return out


def _row_detail(row):
    """说明浮层里的「当日」详情：两个口径都有值就都列出来，只有一个就标清是哪个。"""
    row = row or {}
    off = row.get("official_pct")
    eq = row.get("equal_pct")
    if off is not None and eq is not None:
        return "官方 %s%% / 等权 %s%%（差 %s pp）" % (
            _pct_text(off), _pct_text(eq), _pct_text(row.get("diff_pp")))
    if off is not None:
        return "%s%%（官方板块指数）" % _pct_text(off)
    if eq is not None:
        return "%s%%（等权自算）" % _pct_text(eq)
    return "%s%%" % _pct_text(row.get("pct"))

class ConceptPlot(_EmotionPlot):
    """概念页作图区：在 _EmotionPlot 上补一条 0 值实线（涨跌分界）。

    其余（十字光标、双轴读数、量程、注脚）全部沿用 _EmotionPlot 的 render(spec) 契约，
    避免两套作图代码漂移。0 线只在 spec 带 ``zero_line`` 时显示。
    """

    def __init__(self, parent=None):
        super().__init__(parent=parent)
        self._zero_line = pg.InfiniteLine(angle=0, movable=False)
        self._zero_line.setZValue(15)
        self.getPlotItem().addItem(self._zero_line, ignoreBounds=True)
        self._zero_line.hide()

        # 盘中每 2 分钟重绘一次，重绘不能把用户正在看的东西顶掉：手动缩放/平移的视图
        # 与鼠标位置（十字光标）都记下来，render 时还原
        self._view_pin = None        # 用户手动缩放/平移后的视图范围
        self._view_dates = None      # 上面那份视图对应的交易日轴（轴变了就作废）
        self._last_mouse = None      # 最后一次场景鼠标位置（重绘后按它复活十字光标）
        try:
            self.getPlotItem().vb.sigRangeChangedManually.connect(self._on_manual_range)
        except Exception:
            pass

    def _on_manual_range(self, *_args):
        """用户滚轮/拖拽 = 手动视图：记下来，之后 render 还原它。"""
        try:
            self._view_pin = self.getPlotItem().vb.viewRange()
            self._view_dates = tuple(self._dates or ())
        except Exception:
            self._view_pin = None
            self._view_dates = None

    def _on_scene_mouse(self, evt):
        """记下场景鼠标位置（render 会把十字光标藏掉，画完照这个位置复活）。"""
        try:
            self._last_mouse = evt[0] if evt else None
        except Exception:
            self._last_mouse = None
        return super()._on_scene_mouse(evt)

    def mouseDoubleClickEvent(self, event):
        """双击 = 解除视图固定、回到默认范围（否则缩放一次就退不回来了）。"""
        self._view_pin = None
        self._view_dates = None
        super().mouseDoubleClickEvent(event)
        try:
            self.render(self._spec)
        except Exception:
            pass

    def _apply_plot_style(self):
        # _EmotionPlot.__init__ 末尾会调到这里，此刻 _zero_line 还不存在 → 取值兜底
        super()._apply_plot_style()
        line = getattr(self, "_zero_line", None)
        if line is not None:
            line.setPen(pg.mkPen(self._pal["border_strong"], width=1))

    def render(self, spec):
        spec = dict(spec or {})
        dates = tuple(str(d) for d in (spec.get("dates") or ()))
        # 还原用户在看的视图：日期轴没变才算数，换了区间说明是新的一次渲染
        pin = self._view_pin if (dates and dates == self._view_dates) else None
        if pin is None:
            self._view_pin = None
            self._view_dates = None
        # 十字光标：base.render 会先 _hide_cross()，这里记着鼠标位置，画完复活
        cross = self._last_mouse if (dates and self._cross_x is not None) else None
        self._zero_line.setVisible(bool(spec.get("zero_line")) and bool(spec.get("dates")))
        self._zero_line.setPos(0.0)
        super().render(spec)
        if pin is not None:
            try:
                self.getPlotItem().vb.setRange(xRange=pin[0], yRange=pin[1], padding=0)
            except Exception:
                pass
        if cross is not None:
            try:
                self._on_scene_mouse((cross,))
            except Exception:
                pass


class _ConceptWorker(SafeWorker):
    """后台取数线程：快照 / 定稿 / 成分校核 / 历史回填 / 补缺口（都不在 UI 线程里跑）。

    心跳：每 50 个板块往日志发一行，长任务（成分校核约 10 分钟）不会看着像卡死。
    """

    sig_log = pyqtSignal(str)
    sig_done = pyqtSignal(dict)

    def __init__(self, service, mode="snapshot", parent=None):
        super().__init__(parent)
        self._svc = service
        self._mode = str(mode or "snapshot")

    def _beat(self, label):
        def _progress(i, total, board, _err):
            if i % 50 == 0 or i == total:
                self.sig_log.emit("[概念追踪] %s %d/%d（%s）"
                                  % (label, i, total, getattr(board, "name", "")))
        return _progress

    def _run(self):
        svc = self._svc
        if self._mode == "constituents":
            res = svc.refresh_constituents(progress=self._beat("成分校核"))
        elif self._mode == "backfill":
            res = svc.backfill(progress=self._beat("历史回填"))
        elif self._mode == "heal":
            res = svc.heal_gaps(progress=self._beat("补缺口"))
        else:
            now = _now()
            if not _is_trade_day(now):
                # 非交易日：用「最近交易日」的收盘行情补一次定稿（不写今天，避免污染历史），
                # 这样点「行情」也能看到最近交易日的概念数据。
                last_close = _last_trade_close_dt(now)
                if last_close is None:
                    res = {"skipped": "not_trade_day",
                           "hint": "非交易日：不做取数，下面显示最近一个交易日的数据"}
                else:
                    res = svc.finalize(now=last_close)
                    if isinstance(res, dict):
                        res.setdefault("finalized", True)
                        res.setdefault("last_trade_day", True)
            elif now.hour * 100 + now.minute >= 1505:
                # 盘后顺手定稿（含官方指数校验）：历史曲线才会天天往前走，一天只跑一次
                res = svc.finalize(now=now)
                if isinstance(res, dict):
                    # 定稿轮必须重绘（表格/折线换成 days/ 的定稿值），别被「无变动」跳过
                    res.setdefault("finalized", True)
            elif now.hour * 100 + now.minute < 930:
                # 早盘开盘前（00:00~09:29）大盘还没撮合，官方快照给的还是**上一交易日**的
                # 收盘值；照收就会被贴上今天的日期写进 intraday.json，凭空多出一个假交易日
                res = {"skipped": "before_open",
                       "hint": "开盘前：不做取数，下面显示最近一个交易日的数据"}
            else:
                # 盘中要快：只取官方板块指数（2 个请求 1.43s）当排序/绘图值，
                # 等权自算（全市场个股快照 4.6s）留给盘后定稿
                res = svc.snapshot(save=True, with_equal=False, now=now)
        self.sig_done.emit(res if isinstance(res, dict) else {"result": res})


class ConceptPage(QWidget):
    """概念追踪页（嵌在贪恐面板第 4 个页签里）。

    参数
    ----
    provider  行情数据源（本地实时/日线兜底用；不传则只能走官方快照）。
    settings  QSettings（读「数据源」页签里的 Fuyao Key；不传则自己开一份 INI）。
    log_cb    写主窗口日志的回调。
    auto_refresh  切到本页时自动取一次当日行情（测试里关掉，避免联网）。
    """

    def __init__(self, parent=None, is_dark=True, provider=None, settings=None,
                 log_cb=None, auto_refresh=True):
        super().__init__(parent)
        self._is_dark = bool(is_dark)
        self._provider = provider
        self._settings = settings
        self._log_cb = log_cb
        self._auto_refresh = bool(auto_refresh)
        self._svc = None
        self._svc_key = None
        self._worker = None
        self._const_worker = None
        self._backfill_worker = None
        self._heal_worker = None
        self._busy = set()          # 正在跑的任务模式（成功/异常结束都会移除）
        self._activated = False
        self._auto_ms = max(30, int(ccfg.INTRADAY_REFRESH_S)) * 1000
        # 盘中自动刷新定时器（首次进页启动，常开）：定时器与降频公式收口在
        # ui/intraday_timer.py；总闸＝「自动刷新开着 且 进过本页」（进页时判过一次）
        self._refresher = IntradayRefresher(
            self, self._auto_ms, self._auto_tick,
            enabled=lambda: bool(self._auto_refresh and self._activated))
        self._final_meta = {}        # 今天已定稿 → {"ts": days/ 的定稿时刻}（信息栏报「定稿」）
        self._round_sig = None       # 自动刷新上一轮的指纹（判「这一轮要不要重绘」）
        self._auto_fail = 0          # 自动刷新连续失败次数（降频用）
        self._heal_sig = ""          # 试过一轮的断档指纹（补不上时别每 2 分钟重跑）
        self._user_sort = None       # 用户点过的排序列/序（重绘后沿用）
        self._intraday_meta = {}     # 当前盘中的 ts/vendor_ts/changed（信息栏用）
        self._latest = []
        self._all_dates = []
        self._intraday_date = ""
        self._intraday_rows = []
        self._source_label = ""
        self._days_cache = {}
        self._matrix_cache = {}
        self._drawn = []          # [(thscode, name, color)] —— 供图例/说明浮层用
        self._info_extra = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setMinimumSize(0, 0)
        self._build_ui()
        # 记住用户点的排序：每 2 分钟重绘一次，不能把他点的列打回「当日降序」
        self._table.horizontalHeader().sortIndicatorChanged.connect(self._on_sort_changed)
        self.apply_theme(self._is_dark)

    def minimumSizeHint(self):
        return QSize(0, 0)

    def resizeEvent(self, event):
        """跟随宽度重排列宽（首次渲染时视口宽度还没定，只能等 resize 补一次）。"""
        super().resizeEvent(event)
        if self._table.columnCount():
            self._fit_columns(self._table.columnCount())

    # ── 构建 ────────────────────────────────────────────────────────────
    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(scaled_size(4), scaled_size(2), scaled_size(4), 0)
        lay.setSpacing(scaled_size(theme_tokens.SPACE["xs"]))

        top = QHBoxLayout()
        top.setSpacing(scaled_size(theme_tokens.SPACE["xs"]))
        self._range_combo = QComboBox()
        self._range_combo.addItems([name for name, _d in _RANGE_DAYS])
        self._range_combo.setToolTip("回看范围（按自然日过滤已落盘的交易日）")
        self._range_combo.setMinimumWidth(0)
        top.addWidget(self._range_combo)

        self._family_btn = QToolButton()
        self._family_btn.setPopupMode(QToolButton.InstantPopup)
        self._family_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self._family_btn.setToolTip("板块族多选（概念 / 细分行业 / 一级行业 / 地域 / 特色）")
        self._family_menu = QMenu(self._family_btn)
        self._family_actions = {}
        for key, label, _pre in ccfg.FAMILIES:
            act = QAction(label, self._family_menu)
            act.setCheckable(True)
            act.setChecked(True)
            act.toggled.connect(self._on_family_toggled)
            self._family_menu.addAction(act)
            self._family_actions[key] = act
        self._family_menu.addSeparator()
        act_all = QAction("全选", self._family_menu)
        act_all.triggered.connect(lambda: self._set_all_families(True))
        self._family_menu.addAction(act_all)
        self._family_btn.setMenu(self._family_menu)
        top.addWidget(self._family_btn)

        self._up_chk = QCheckBox("涨")
        self._up_chk.setChecked(True)
        self._up_chk.setToolTip("画涨幅前 N 的板块")
        self._down_chk = QCheckBox("跌")
        self._down_chk.setChecked(True)
        self._down_chk.setToolTip("画跌幅前 N 的板块（与涨幅榜互斥，不会重复画同一条）")
        top.addWidget(self._up_chk)
        top.addWidget(self._down_chk)

        self._topn_combo = QComboBox()
        self._topn_combo.addItems(list(_TOP_N_ITEMS))
        self._topn_combo.setCurrentText("5")
        self._topn_combo.setToolTip("涨/跌各取前 N 个板块（默认各 5，共 10 条线）")
        self._topn_combo.setMinimumWidth(0)
        top.addWidget(self._topn_combo)

        # 「自定义」区间才显示（与贪恐页同款写法：默认隐藏，选了才出现）
        self._start_edit = QDateEdit()
        self._start_edit.setCalendarPopup(True)
        self._start_edit.setDisplayFormat("yyyy-MM-dd")
        self._start_edit.setVisible(False)
        self._start_edit.setToolTip("自定义起始日期")
        self._end_edit = QDateEdit()
        self._end_edit.setCalendarPopup(True)
        self._end_edit.setDisplayFormat("yyyy-MM-dd")
        self._end_edit.setDate(QDate.currentDate())
        self._end_edit.setVisible(False)
        self._end_edit.setToolTip("自定义结束日期")
        top.addWidget(self._start_edit)
        top.addWidget(self._end_edit)

        top.addStretch()
        self._reload_btn = QPushButton("行情")
        self._reload_btn.setFixedHeight(scaled_size(24))
        self._reload_btn.setCursor(Qt.PointingHandCursor)
        self._reload_btn.setToolTip("取一次当日全市场行情并重算全部板块（盘中给实时、盘后给定稿）")
        self._reload_btn.clicked.connect(self._on_reload)
        top.addWidget(self._reload_btn)
        self._const_btn = QPushButton("成分")
        self._const_btn.setFixedHeight(scaled_size(24))
        self._const_btn.setCursor(Qt.PointingHandCursor)
        self._const_btn.setToolTip("逐个板块向同花顺校核成分表（约 10 分钟，后台跑；每周一次）")
        self._const_btn.clicked.connect(self._on_constituents)
        top.addWidget(self._const_btn)
        self._backfill_btn = QPushButton("回填")
        self._backfill_btn.setFixedHeight(scaled_size(24))
        self._backfill_btn.setCursor(Qt.PointingHandCursor)
        self._backfill_btn.setToolTip("补历史交易日（约 10 分钟，后台跑）——"
                                      "新装的机器点一次，折线才有历史可看")
        self._backfill_btn.clicked.connect(self._on_backfill)
        top.addWidget(self._backfill_btn)
        lay.addLayout(top)

        self._info = QLabel("")
        self._info.setWordWrap(True)
        lay.addWidget(self._info)

        self._plot = ConceptPlot()
        lay.addWidget(self._plot, 3)

        self._table = QTableWidget(0, 4 + _TABLE_TAIL + 1)
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.setWordWrap(False)
        self._table.setStyleSheet("QTableWidget::item { text-align: center; }")
        self._table.setMinimumHeight(scaled_size(80))
        lay.addWidget(self._table, 2)

        self._range_combo.currentTextChanged.connect(self._on_range_changed)
        self._start_edit.dateChanged.connect(self._on_custom_date_changed)
        self._end_edit.dateChanged.connect(self._on_custom_date_changed)
        self._up_chk.toggled.connect(self._on_pick_changed)
        self._down_chk.toggled.connect(self._on_pick_changed)
        self._topn_combo.currentTextChanged.connect(self._on_pick_changed)
        self._range_combo.setCurrentText(_DEFAULT_RANGE)
        self._restore_ui_state()      # 上次的选择优先于默认值（坏数据自动回落）
        self._sync_family_text()
        disable_scroll_on_selectors(self)

    # ── 设置持久化（data/settings.ini，与「数据源 Key」同一份 QSettings）─────
    def _ui_settings(self):
        """读设置用的 QSettings（与 Key 解析同一份）；取不到返回 None（＝不持久化）。"""
        if self._settings is not None:
            return self._settings
        try:
            from engine.app_settings import qsettings
            settings = qsettings()
            self._settings = settings
            return settings
        except Exception:
            return None

    def _restore_ui_state(self):
        """把上次的选择装回控件（构造末尾调一次）：族 → 区间 → 起止 → 前N → 涨跌。

        全程 blockSignals：恢复过程不得触发 refresh() 或反向写回设置；
        每一项单独校验，坏值直接跳过（保持默认），绝不抛异常。
        """
        settings = self._ui_settings()
        if settings is None:
            return
        state = plot_settings.load(_UI_SECTION, _UI_SPEC, settings)
        fams = [k for k in state["families"] if k in ccfg.FAMILY_KEYS]
        for key, act in self._family_actions.items():
            act.blockSignals(True)
            act.setChecked((not fams) or (key in fams))
            act.blockSignals(False)
        if state["range"] in dict(_RANGE_DAYS):
            self._range_combo.blockSignals(True)
            self._range_combo.setCurrentText(state["range"])
            self._range_combo.blockSignals(False)
        for edit, key in ((self._start_edit, "custom_start"),
                          (self._end_edit, "custom_end")):
            day = QDate.fromString(state[key], "yyyyMMdd")
            if day.isValid():
                edit.blockSignals(True)
                edit.setDate(day)
                edit.blockSignals(False)
        if state["topn"] in _TOP_N_ITEMS:
            self._topn_combo.blockSignals(True)
            self._topn_combo.setCurrentText(state["topn"])
            self._topn_combo.blockSignals(False)
        for chk, key in ((self._up_chk, "up"), (self._down_chk, "down")):
            chk.blockSignals(True)
            chk.setChecked(bool(state[key]))
            chk.blockSignals(False)
        custom = self._range_combo.currentText() == "自定义"
        self._start_edit.setVisible(custom)
        self._end_edit.setVisible(custom)

    def _save_ui_state(self):
        """把当前选择写回设置（挂在各控件的槽末尾，不新增信号）。"""
        settings = self._ui_settings()
        if settings is None:
            return
        plot_settings.save(_UI_SECTION, {
            "families": sorted(self._families()),
            "range": self._range_combo.currentText(),
            "custom_start": self._start_edit.date().toString("yyyyMMdd"),
            "custom_end": self._end_edit.date().toString("yyyyMMdd"),
            "topn": self._topn_combo.currentText(),
            "up": bool(self._up_chk.isChecked()),
            "down": bool(self._down_chk.isChecked()),
        }, settings)

    # ── 服务 / 数据 ──────────────────────────────────────────────────────
    def _log(self, msg):
        if self._log_cb is None:
            return
        try:
            self._log_cb(msg)
        except Exception:
            pass

    def _ensure_service(self, rebuild=False):
        """按需建服务；Key 变了（用户刚在设置里填好）就重建客户端。"""
        from engine.concept import fuyao
        from engine.concept import service as cservice

        settings = self._settings
        if settings is None:
            try:
                from engine.app_settings import qsettings
                settings = qsettings()
                self._settings = settings
            except Exception:
                settings = None
        try:
            key = fuyao.resolve_api_key(settings=settings)
        except Exception:
            key = ""
        if self._svc is not None and not rebuild and key == self._svc_key:
            return self._svc
        try:
            client = fuyao.FuyaoClient(api_key=key, logger=self._log) if key else None
            self._svc = cservice.ConceptService(
                client=client, provider=self._provider, log=self._log)
        except Exception as exc:
            self._log("[概念追踪] 初始化失败：%s" % exc)
            self._svc = None
            return None
        self._svc_key = key
        return self._svc

    def activate(self):
        """切到本页：读盘重画；首次进入且允许自动刷新时取一次当日行情并开自动刷新。"""
        first = not self._activated
        self._activated = True
        self.refresh(reload=True)
        if first and self._auto_refresh:
            # 有断档先补历史（机器休眠错过盘后定稿就会断档）；补完由定时器接上当日行情
            if not self._start_gap_heal():
                self._on_reload(auto=True)
            self._start_auto_timer()

    def on_panel_refresh(self):
        """主面板 refresh() 转调：没进过本页就什么都不做（零开销、不联网）。"""
        if self._activated:
            self.refresh(reload=True)

    def refresh(self, reload=False):
        """读盘并重画（不联网）。``reload`` 为真时先清页内缓存。"""
        if reload:
            self._days_cache = {}
            self._matrix_cache = {}
        self._load_latest()
        self._render_chart()
        self._render_table()
        self._update_info()

    # ── 盘中自动刷新（定时器常开、到点判时段）─────────────────────────────
    @property
    def _auto_timer(self):
        """既有调用点读的定时器对象（实现见 ui/intraday_timer.py）。"""
        return self._refresher.timer

    def _start_auto_timer(self):
        """启动盘中自动刷新定时器（只建一次；之后一直开着）。

        刻意不在「离开本页 / 收盘」时停表：09:00 开机、09:30 开盘是最常见的用法，
        按可见性或时段停表会让整个交易日一次都不刷新（旧版踩过这个坑）。
        """
        self._refresher.start()

    def _finalized_today(self, now=None):
        """今天的定稿文件是否已写进 days/（盘后的自动定稿一天只做一次）。"""
        try:
            today = (now or _now()).strftime("%Y%m%d")
            return today in set(cstore.day_dates())
        except Exception:
            return True          # 读不到就别自动定稿，免得每 2 分钟重跑一次

    def _auto_tick(self):
        """自动刷新一轮：只在交易日、且该有事可做的时段才真的取数。

        判据全放在这里（而不是靠起停定时器），所以 09:00 开机、10:00 才切到本页、
        15:10 才打开软件这些情形都能各归各位。
        """
        if not (self._auto_refresh and self._activated):
            return
        if self._running_mode():
            return                              # 已有任务在跑（手动或自动）→ 这轮跳过
        if self._svc is None or not self._has_client():
            # Key 可能是会话中途才在设置里填好的（首次进页时还没配）→ _ensure_service 会比对
            # Key 并重建客户端。少了这一步 _svc.client 永远是 None，自动刷新会一直空转：
            # 2026-09-22 之后数据停在 9/22、日志里再没有任何概念取数记录，就是这个原因。
            if self._ensure_service() is None or not self._has_client():
                return
        if self._heal_due()[1]:
            # 断档自愈优先于当日行情：补的是历史（非交易日也照样该补）→ 放在交易日/时段
            # 判据之前。补完由下一轮定时器接上当日的快照。
            self._start_worker("heal")
            return
        now = _now()
        phase = market_session.intraday_phase(now)
        if phase in (market_session.OFF_DAY, market_session.PRE_OPEN,
                     market_session.LUNCH):
            # 非交易日：取了会把上一交易日收盘值贴到今天
            # 开盘前：官方快照给的是上一交易日收盘值
            # 午休：行情不动，连着几轮 0/M 会被误读成「不是实时价」
            return
        if phase == market_session.POST_CLOSE and self._finalized_today(now):
            return                              # 盘后：今天已定稿，不必每 2 分钟重跑
        self._start_worker("snapshot", auto=True)

    # ── 取用 ────────────────────────────────────────────────────────────
    def _rows_of(self, date):
        """某交易日的全板块明细（定稿优先；只有盘中快照的那天用快照兜底）。"""
        payload = self._days_cache.get(date)
        if payload is None:
            try:
                payload = cstore.load_day(date) or {}
            except Exception:
                payload = {}
            self._days_cache[date] = payload
        rows = list(payload.get("boards") or ())
        if not rows and date and date == self._intraday_date:
            rows = list(self._intraday_rows)
        return rows

    def _load_latest(self):
        """已定稿交易日轴 + 当日明细（盘中快照比最后一个定稿日新就用它）。"""
        self._intraday_date = ""
        self._intraday_rows = []
        self._intraday_meta = {}
        try:
            snap = cstore.load_intraday()
        except Exception:
            snap = None
        if isinstance(snap, dict) and snap.get("rows"):
            self._intraday_date = str(snap.get("date") or "")
            self._intraday_rows = list(snap.get("rows") or [])
            # 「采集时刻」优先用官方响应的服务端时间（vendor_ts，毫秒），老文件没有就
            # 退回本地写入时刻；「变动」= 与上一轮相比有多少个板块的值变了
            self._intraday_meta = {
                "ts": str(snap.get("ts") or ""),
                "source": str(snap.get("source") or ""),
                "vendor_ts": snap.get("vendor_ts"),
                "changed": snap.get("changed"),
                "compared": snap.get("compared"),
            }
        days = []
        try:
            days = list(cstore.day_dates())
        except Exception:
            days = []
        if self._intraday_date and self._intraday_date not in days:
            days.append(self._intraday_date)
        self._all_dates = sorted(d for d in days if d)
        self._latest = self._rows_of(self._all_dates[-1]) if self._all_dates else []
        last = self._all_dates[-1] if self._all_dates else ""
        src = str((self._days_cache.get(last) or {}).get("source") or "")
        # 今天已定稿（days/ 里有今天的文件）：展示的是定稿值，信息栏要报「定稿」时刻
        self._final_meta = {}
        if last and last == _now().strftime("%Y%m%d"):
            _today_payload = self._days_cache.get(last) or {}
            if _today_payload.get("ts"):
                self._final_meta = {"ts": str(_today_payload.get("ts") or "")}
        if last and last == self._intraday_date and not src:
            # 当天还没定稿：来源取盘中快照自己的 source（fuyao-index / fuyao-snapshot /
            # local-realtime）——图注与说明浮层要靠它判口径，写死"盘中快照"会判不出来
            src = str((self._intraday_meta or {}).get("source") or "") or "盘中快照"
        self._source_label = src

    def _view_dates(self):
        """范围过滤后的交易日轴（升序）；区间内没数据就退回全部。"""
        dates = list(self._all_dates)
        text = self._range_combo.currentText()
        if text == "自定义":
            start = self._start_edit.date().toString("yyyyMMdd")
            end = self._end_edit.date().toString("yyyyMMdd")
            picked = [d for d in dates if start <= d <= end]
            return picked or dates
        days = dict(_RANGE_DAYS).get(text, 14)
        if days > 0:
            cutoff = (_now() - timedelta(days=days)).strftime("%Y%m%d")
            picked = [d for d in dates if d >= cutoff]
            if picked:
                return picked
        return dates

    def _matrix(self, dates):
        """{thscode: {date: pct}} —— 一次读盘，结果按日期轴缓存。"""
        key = tuple(dates)
        hit = self._matrix_cache.get(key)
        if hit is not None:
            return hit
        out = {}
        for date in dates:
            for item in self._rows_of(date):
                code = str(item.get("thscode") or "").upper()
                if code:
                    out.setdefault(code, {})[date] = item.get("pct")
        self._matrix_cache[key] = out
        return out

    @staticmethod
    def _series(cell, dates):
        """按日期轴取一条曲线（缺值给 NaN，不插值）。"""
        return [cell.get(d) for d in dates]

    def _families(self):
        return {k for k, act in self._family_actions.items() if act.isChecked()}

    def _filtered(self):
        """按族过滤后的当日明细行（无值的也留着，表里显示「--」）。"""
        fams = self._families()
        return [r for r in self._latest if str(r.get("family") or "") in fams]

    def _picks(self):
        """图上要画哪些板块：涨幅前 N + 跌幅前 N（两组互斥、可分别勾选）。"""
        n = int(self._topn_combo.currentText() or 5)
        up_n = n if self._up_chk.isChecked() else 0
        down_n = n if self._down_chk.isChecked() else 0
        if not up_n and not down_n:
            return []
        rows = self._filtered()
        need = max(up_n, down_n)
        if up_n and down_n:
            mv = ccompute.top_movers(rows, n=n)
            picks = [(r, "up") for r in mv["up"][:up_n]] + [(r, "down") for r in mv["down"][:down_n]]
        elif up_n:
            picks = [(r, "up") for r in ccompute.top_movers(rows, n=need)["up"][:up_n]]
        else:
            picks = [(r, "down") for r in ccompute.top_movers(rows, n=need)["down"][:down_n]]
        return picks

    # ── 渲染 ────────────────────────────────────────────────────────────
    def _render_chart(self):
        dates = self._view_dates()
        picks = self._picks() if dates else []
        matrix = self._matrix(dates) if dates else {}
        curves, drawn = [], []
        up_i = down_i = 0
        for row, side in picks:
            code = str(row.get("thscode") or "").upper()
            name = str(row.get("name") or code)
            if side == "up":
                color = UP_COLORS[up_i % len(UP_COLORS)]
                up_i += 1
            else:
                color = DOWN_COLORS[down_i % len(DOWN_COLORS)]
                down_i += 1
            curves.append({"name": name, "color": color, "width": 2,
                           "ys": self._series(matrix.get(code) or {}, dates)})
            drawn.append((code, name, color))
        self._drawn = drawn
        if not curves:
            self._plot.render({"dates": [], "curves": [],
                               "empty_text": self._empty_hint()})
            return
        vals = [v for c in curves for v in c["ys"]]
        lo, hi = _nice_range(vals)
        n = int(self._topn_combo.currentText() or 5)
        bits = []
        if self._up_chk.isChecked():
            bits.append("涨前%d" % n)
        if self._down_chk.isChecked():
            bits.append("跌前%d" % n)
        note = "%s（%%）· %s · %d 个交易日 · 数据源 %s" % (
            _caliber(self._source_label)[0], " / ".join(bits) or "未选",
            len(dates), self._source_label or "未知")
        self._plot.render({"dates": dates, "curves": curves, "zero_line": True,
                           "y_range": (lo, hi), "left_decimals": 2, "left_unit": "%",
                           "note": note})

    def _empty_hint(self):
        if not self._all_dates:
            return "暂无数据 —— 点上方「行情」取一次当日全市场行情"
        if not self._up_chk.isChecked() and not self._down_chk.isChecked():
            return "勾选「涨」或「跌」才会画线"
        return "当前板块族下没有可用板块"

    def _render_table(self):
        dates = self._view_dates()
        tail = list(reversed(dates[-_TABLE_TAIL - 1:-1])) if len(dates) > 1 else []
        headers = ["板块", "族", "成分", "当日"] + [d[4:] for d in tail] + ["累计"]
        rows = self._filtered()

        def _key(row):
            v = _num(row.get("pct"))
            return -1e9 if v != v else v

        rows.sort(key=_key, reverse=True)
        matrix = self._matrix(dates) if dates else {}

        keep = self._table_state()
        self._table.setSortingEnabled(False)
        self._table.setRowCount(0)
        self._table.clear()
        # 列数要跟着区间变（短区间只有 <5 个「前 k 日」）→ 先裁剪再设表头，
        # 否则会多出几个没有表头的空列
        self._table.setColumnCount(len(headers))
        self._table.setHorizontalHeaderLabels(headers)
        for c in range(len(headers)):
            item = self._table.horizontalHeaderItem(c)
            if item is not None:
                item.setTextAlignment(Qt.AlignCenter)
        self._table.setUpdatesEnabled(False)
        self._table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            code = str(row.get("thscode") or "").upper()
            cell = matrix.get(code) or {}
            fam = str(row.get("family") or "")
            members = row.get("members")
            self._table.setItem(i, 0, _text_item(row.get("name") or code))
            self._table.setItem(i, 1, _text_item(ccfg.FAMILY_LABELS.get(fam, fam)))
            self._table.setItem(i, 2, _Cell("--" if not members else str(members),
                                            None if not members else int(members)))
            self._table.setItem(i, 3, _pct_item(cell.get(dates[-1]) if dates else None))
            for k, date in enumerate(tail, 4):
                self._table.setItem(i, k, _pct_item(cell.get(date)))
            self._table.setItem(i, len(headers) - 1,
                                _pct_item(_compound([cell.get(d) for d in dates])))
        self._table.setUpdatesEnabled(True)
        self._table.setSortingEnabled(True)
        # 显式按「当日」降序：setSortingEnabled(True) 会按表头当前指示器重排，
        # 不指明的话可能按第 0 列（板块名）排，把涨跌幅排序悄悄弄没了
        # 默认当日降序；用户点过别的列就沿用他点的（重绘不能把他的排序打回去）
        col, order = self._user_sort or (3, Qt.DescendingOrder)
        if not (0 <= int(col) < len(headers)):
            col, order = 3, Qt.DescendingOrder      # 换区间后列变少，旧排序指标可能越界
        self._table.sortItems(col, order)
        self._fit_columns(len(headers))
        self._restore_table_state(keep)
        self._table.setToolTip("按当日等权涨跌幅降序；「累计」= %s 区间累计"
                               % (self._range_combo.currentText() or "全部"))

    def _on_sort_changed(self, col, order):
        """记住用户点的排序列/序（render 时按它 sortItems，默认才是当日降序）。"""
        try:
            self._user_sort = (int(col), order)
        except Exception:
            self._user_sort = None

    def _table_state(self):
        """重绘前记下用户看到的位置：滚动条、选中行。

        盘中每 2 分钟重绘一次，不记的话表格会跳回顶部、选中行也没了。
        """
        table = self._table
        code = ""
        try:
            row = table.currentRow()
            item = table.item(row, 0) if row >= 0 else None
            code = str(item.text()) if item is not None else ""
        except Exception:
            code = ""
        try:
            v = table.verticalScrollBar().value()
            h = table.horizontalScrollBar().value()
        except Exception:
            v = h = 0
        return {"v": v, "h": h, "code": code}

    def _restore_table_state(self, keep):
        """把 _table_state() 记下的东西放回去（先选中、再滚动，免得选中把滚动拉走）。"""
        keep = keep or {}
        code = str(keep.get("code") or "")
        if code:
            for i in range(self._table.rowCount()):
                item = self._table.item(i, 0)
                if item is not None and str(item.text()) == code:
                    self._table.selectRow(i)
                    break
        try:
            self._table.verticalScrollBar().setValue(int(keep.get("v") or 0))
            self._table.horizontalScrollBar().setValue(int(keep.get("h") or 0))
        except Exception:
            pass

    def _fit_columns(self, count):
        """列宽：名称宽、数字窄；列数少时把「板块」列拉宽填满。"""
        widths = [scaled_size(128), scaled_size(58), scaled_size(48), scaled_size(64)]
        widths += [scaled_size(58)] * max(0, count - 5)
        widths.append(scaled_size(64))
        avail = max(0, self._table.viewport().width() - 4)
        extra = avail - sum(widths) if avail else 0
        if extra > 0:
            widths[0] += extra
        for c, w in enumerate(widths[:count]):
            self._table.setColumnWidth(c, max(scaled_size(40), w))

    def _update_info(self):
        parts = []
        if self._all_dates:
            parts.append("数据 %s" % self._all_dates[-1])
        if self._latest:
            n_q = sum(1 for r in self._latest if _num(r.get("pct")) == _num(r.get("pct")))
            parts.append("%d/%d 个板块有值" % (n_q, len(self._latest)))
            stale = sum(1 for r in self._latest if r.get("stale"))
            if stale:
                parts.append("⚠%d 个板块成分疑似过期" % stale)
        if self._source_label:
            parts.append("来源 %s" % self._source_label)
        if self._final_meta.get("ts"):
            # 今天已定稿：表格/折线是 days/ 的定稿值，别再把盘中最后一轮的「采集」当它的时刻
            parts.append("定稿 %s" % _hhmmss(self._final_meta.get("ts")))
        elif self._intraday_date:
            # 「采集」= 官方响应的服务端时刻（比本机时钟可信）；「较上一轮变动 N/M」是
            # 判「数据活的吗」的硬证据：0/M 说明这一轮一个板块都没变。
            # 包一层 try：信息栏只是展示，任何格式化意外都不该把整轮 refresh 打断。
            try:
                parts.extend(_intraday_stamp_parts(self._intraday_meta))
            except Exception:
                pass
        if len(self._all_dates) == 1:
            # 刚装的机器只有当天一个点，折线看不出走势——明说一句，别让人以为坏了
            parts.append("只有 1 个交易日：点「回填」补历史")
        gap = self._gap_days()
        if gap:
            # 断档（机器休眠错过盘后定稿等）：明说缺哪几天，否则「数据只到 9/22」看着像坏了
            parts.append(_gap_text(gap))
        if self._svc is not None:
            try:
                # 没配 Key / 客户端没就绪时「点成分」是死路：直接说清走的是哪条路
                st = datasource_status.state(self._svc, self._settings)
                if st != datasource_status.READY:
                    parts.append(datasource_status.hint_for(st))
                elif self._svc.constituents_due():
                    parts.append("成分表待校核（点「成分」）")
            except Exception:
                pass
        if self._info_extra:
            parts.append(self._info_extra)
        if not self._latest:
            parts.append("暂无数据：点上方「行情」取一次当日全市场行情")
        self._info.setText("  ·  ".join(parts))
        self._info.setToolTip(_INFO_TIP)

    # ── 交互 ────────────────────────────────────────────────────────────
    def _on_range_changed(self, text):
        custom = text == "自定义"
        self._start_edit.setVisible(custom)
        self._end_edit.setVisible(custom)
        if custom and self._start_edit.date() < QDate(2020, 1, 1):
            # 起始日从未设过（默认 2000-01-01）时给「近一个月」，别让用户对着空日期
            self._start_edit.setDate(QDate.currentDate().addMonths(-1))
        if self._activated:
            self.refresh()
        self._save_ui_state()

    def _on_custom_date_changed(self, *_args):
        if self._range_combo.currentText() == "自定义" and self._activated:
            self.refresh()
        self._save_ui_state()

    def _on_pick_changed(self, _value=None):
        if self._activated:
            self._render_chart()
        self._save_ui_state()

    def _on_family_toggled(self, _checked=None):
        if not self._families():
            # 一个族都不选会让两张图全空 → 直接回到全选，避免用户以为坏了
            self._set_all_families(True)
            return
        self._sync_family_text()
        if self._activated:
            self.refresh()
        self._save_ui_state()

    def _set_all_families(self, checked):
        for act in self._family_actions.values():
            act.blockSignals(True)
            act.setChecked(bool(checked))
            act.blockSignals(False)
        self._sync_family_text()
        if self._activated:
            self.refresh()
        self._save_ui_state()

    def _sync_family_text(self):
        fams = self._families()
        if len(fams) == len(self._family_actions):
            text = "族：全部"
        else:
            text = "族：" + "+".join(ccfg.FAMILY_LABELS.get(k, k)
                                    for k in ccfg.FAMILY_KEYS if k in fams)
        self._family_btn.setText(text)

    # ── 后台取数 ────────────────────────────────────────────────────────
    def _on_backfill(self):
        """一次性补历史（异机首次安装后点一次，折线才有历史；官方逐板块约 10 分钟）。"""
        ok = QMessageBox.question(
            self, "回填历史",
            "逐个板块拉同花顺历史日线（默认约 %d 个交易日）。\n"
            "约 10 分钟，在后台跑，其间可以正常用其它界面。\n"
            "（日常缺的交易日会自动补齐；这个按钮是给首次装机补历史的。）\n\n开始吗？"
            % int(ccfg.BACKFILL_SESSIONS),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ok != QMessageBox.Yes:
            return
        self._start_worker("backfill")

    def _on_reload(self, auto=False):
        self._start_worker("snapshot", auto=auto)

    def _on_constituents(self):
        self._start_worker("constituents")

    def _start_worker(self, mode, auto=False):
        slot = {key: attr for key, _label, attr in self._WORKER_SLOTS}.get(mode, "_worker")
        if mode in self._busy:
            self._log("[概念追踪] 该任务已在后台进行中，稍后再试")
            return
        # 三种任务共用一份 service（同一个官方客户端与限流状态）→ 别的模式在跑就别再开一个。
        # 注意要排除自己这一路：sig_done 是在线程里发的，槽函数跑起来时线程可能还没结束，
        # 不排除的话「行情跑完自动转成分校核」会被自己挡掉。
        busy = self._running_mode(exclude=mode)
        if busy:
            self._log("[概念追踪] 已有「%s」任务在后台进行中，等它跑完再试" % busy)
            self._info_extra = "已有任务在后台进行中（%s）" % busy
            self._update_info()
            return
        # 不必强制重建：_ensure_service 自己会比较 Key，用户刚在设置里改过就会自动重建
        svc = self._ensure_service()
        if svc is None:
            self._info_extra = "服务初始化失败（见日志）"
            self._update_info()
            return
        try:
            svc.registry          # 懒加载放在 UI 线程做完，别留到子线程里抢
        except Exception:
            pass
        worker = _ConceptWorker(svc, mode=mode, parent=self)
        worker.sig_log.connect(self._log)
        worker.sig_done.connect(lambda res, m=mode, a=auto: self._on_worker_done(m, res, a))
        # _run() 抛未捕获异常时 SafeWorker 只发 sig_error（不发 sig_done）→ 也挂 finished，
        # 保证「占用」能解除、按钮不会一直灰着
        worker.sig_error.connect(lambda msg, m=mode: self._on_worker_error(m, msg))
        worker.finished.connect(lambda m=mode: self._on_worker_finished(m))
        setattr(self, slot, worker)
        self._busy.add(mode)
        self._worker_button(mode).setEnabled(False)
        self._info_extra = {"constituents": "正在校核成分（后台，约 10 分钟）",
                            "backfill": "正在回填历史（后台，约 10 分钟）",
                            "heal": "正在补齐缺失的交易日（后台）",
                            }.get(mode, "自动刷新中…" if auto else "正在取当日行情（后台）")
        self._update_info()
        worker.start()

    def _worker_button(self, mode):
        # 「补缺口」与「回填」是同一类活儿（都逐板块取官方历史）→ 共用「回填」按钮的占用态
        return {"constituents": self._const_btn,
                "backfill": self._backfill_btn,
                "heal": self._backfill_btn}.get(mode, self._reload_btn)

    def _on_worker_error(self, mode, msg):
        """后台未捕获异常：别让它静默（SafeWorker 只会发 sig_error，不会发 sig_done）。"""
        self._log("[概念追踪] %s 后台异常：%s" % (mode, msg))
        self._info_extra = "后台异常：%s" % msg
        self._update_info()

    def _on_worker_finished(self, mode):
        """线程真正结束（成功或异常都算）→ 解除占用、复位按钮。"""
        self._busy.discard(mode)
        self._worker_button(mode).setEnabled(True)

    def _on_worker_done(self, mode, res, auto=False):
        # 本任务已出结果：先解除占用，否则紧接着要转的「成分校核」会被自己挡掉
        # （sig_done 是在线程里发的，此刻线程可能还没退出，isRunning() 仍是 True）
        self._busy.discard(mode)
        self._worker_button(mode).setEnabled(True)
        res = res if isinstance(res, dict) else {}
        err = str(res.get("error") or "")
        self._info_extra = ""
        if not err and res.get("skipped"):
            self._info_extra = str(res.get("hint") or "")
            self._log("[概念追踪] %s" % (self._info_extra or res["skipped"]))
        elif err:
            self._auto_fail = self._auto_fail + 1 if auto else 0
            hint = str(res.get("hint") or "")
            self._info_extra = "取数失败：%s%s" % (err, ("（%s）" % hint) if hint else "")
            if self._auto_fail <= 1 or self._auto_fail % 5 == 0:
                self._log("[概念追踪] %s 失败：%s %s" % (mode, err, hint))
        elif mode == "backfill":
            self._log("[概念追踪] 历史回填完成（%s）" % _brief(res))
        elif mode == "heal":
            self._log("[概念追踪] 缺日补齐完成（%s）" % _brief(res))
        elif mode != "constituents" and not auto:
            # 盘中自动刷新每 2 分钟一轮，成功就不刷日志了（信息栏已有采集时刻与变动）
            self._log("[概念追踪] 行情已刷新（%s）" % _brief(res))
        if auto and mode == "snapshot" and self._same_round(res):
            # 与上一轮逐位一致：只刷新信息栏的「采集 / 变动」，不重绘 —— 免得表格跳回
            # 顶部、图表缩放被顶回去、十字光标被清掉
            self._load_latest()
            self._update_info()
        else:
            self.refresh(reload=True)
        # 成分校核**不自动跟跑**：它是 854 个请求、约 10 分钟的后台任务，跟在行情后面
        # 启动会让人以为「行情要跑十分钟」（旧版就这样）。只在信息栏提示待校核，由用户
        # 自己决定什么时候点「成分」。
        if (mode != "constituents" and self._auto_refresh
                and not err and self._has_client() and self._constituents_due()):
            self._info_extra = ("成分表距上次校核已满 %d 天，建议点「成分」校核一次"
                                % int(ccfg.CONSTITUENT_REFRESH_DAYS))
            self._update_info()

        self._apply_auto_interval(not err)
    # (模式 key, 界面名, 线程属性名)：四路后台任务共用一份 service，互斥判定要用它
    _WORKER_SLOTS = (("snapshot", "行情", "_worker"),
                     ("constituents", "成分", "_const_worker"),
                     ("backfill", "回填", "_backfill_worker"),
                     ("heal", "补缺口", "_heal_worker"))

    def _same_round(self, res):
        """自动刷新这一轮与上一轮是否同一份数据（同日期/同来源、且无板块变动）。

        ``changed`` 为 None 表示没有可比对象（当天第一轮 / 换了口径）→ 必须重绘；
        定稿轮（``finalized``）也要重绘，因为表格/折线要换成 days/ 的定稿值。
        """
        res = res if isinstance(res, dict) else {}
        sig = (str(res.get("date") or ""), str(res.get("source") or ""),
               res.get("quoted_boards"), res.get("changed"))
        same = (bool(self._round_sig) and sig == self._round_sig
                and res.get("changed") == 0 and not res.get("finalized"))
        self._round_sig = sig
        return same

    def _apply_auto_interval(self, ok):
        """自动刷新连续失败就降频：断网时每 2 分钟一条错误日志没意义。

        「失败几次开始降、降几倍」由 ui/intraday_timer.py 统一定义；
        连续失败次数本身留在本页（错误日志节流也要用）。
        """
        if ok:
            self._auto_fail = 0
        self._refresher.apply_interval(self._auto_fail)

    def _running_mode(self, exclude=""):
        """除 ``exclude``（模式 key）外还有哪路后台任务在跑；返回界面名，没有就是空串。

        以 ``_busy`` 为准而不是 ``isRunning()``：sig_done 在线程内部发出，槽函数跑起来时
        线程往往还没退出，用 isRunning() 会把「刚跑完的行情」误判成仍在占用。
        """
        for key, label, _attr in self._WORKER_SLOTS:
            if key != exclude and key in self._busy:
                return label
        return ""

    def _has_client(self):
        """官方源是否可用（没配 Key 时自动任务一律不启动）。

        判定收口在 engine/datasource_status.py（与信息栏文案同一份依据）。
        """
        return datasource_status.client_ready(self._svc)

    def _constituents_due(self):
        svc = self._svc
        if svc is None:
            return False
        try:
            return bool(svc.constituents_due())
        except Exception:
            return False

    # ── 断档自愈（days/ 断档 → 后台补齐；口径见 engine.concept.service.heal_gaps）────
    def _gap_days(self):
        """``days/`` 里缺的交易日（升序）；没有服务 / 一个历史文件都没有 → 空表。"""
        svc = self._svc
        if svc is None:
            return []
        try:
            return list(svc.gap_days())
        except Exception:
            return []

    def _heal_due(self):
        """``(缺口, 这一轮该不该补)``：有缺口、且这一轮还没试过 → 记指纹并返回 True。

        记指纹是为了「补不上时别每 2 分钟重跑 854 个请求」；下一次启动（或缺口区间变了）
        再试。补成功时缺口本身会消失，指纹自然失效。
        """
        gap = self._gap_days()
        if not gap:
            return [], False
        sig = "%s~%s" % (gap[0], gap[-1])
        if sig == self._heal_sig:
            return gap, False
        self._heal_sig = sig
        return gap, True

    def _start_gap_heal(self):
        """进页自检：有断档就后台补齐。返回是否真的起了任务（没 Key / 没断档 → False）。"""
        if self._ensure_service() is None:
            return False
        if not self._has_client():
            return False
        gap, due = self._heal_due()
        if not due:
            return False
        self._log("[概念追踪] 数据缺 %d 个交易日（%s），后台补齐…"
                  % (len(gap), "、".join(gap[:3])))
        self._start_worker("heal")
        return True

    # ── 主题 / 说明 ─────────────────────────────────────────────────────
    def _field_qss(self, tp, cls):
        return (
            f"{cls} {{ background: {tp['input']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 {scaled_size(6)}px; font-size: {fs(15)}px; }}"
            f"{cls} QAbstractItemView {{ background: {tp['surface']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; }}"
        )

    def _tool_btn_qss(self, tp, cls="QPushButton"):
        return (
            f"{cls} {{ background: {tp['surface_raised']}; color: {tp['text']}; "
            f"border: 1px solid {tp['border']}; border-radius: {theme_tokens.RADIUS}px; "
            f"padding: 0 {scaled_size(8)}px; font-size: {fs(15)}px; }}"
            f"{cls}:hover {{ background: {tp['hover']}; border-color: {tp['focus']}; }}"
            f"{cls}:disabled {{ color: {tp['border_disabled']}; }}"
        )

    def apply_theme(self, is_dark):
        self._is_dark = bool(is_dark)
        tp = theme_tokens.palette(self._is_dark)
        self._plot.apply_theme(tp)
        for widget in (self._range_combo, self._topn_combo):
            widget.setStyleSheet(self._field_qss(tp, "QComboBox"))
        for widget in (self._start_edit, self._end_edit):
            widget.setStyleSheet(self._field_qss(tp, "QDateEdit"))
        self._family_btn.setStyleSheet(self._tool_btn_qss(tp, "QToolButton"))
        for widget in (self._reload_btn, self._const_btn, self._backfill_btn):
            widget.setStyleSheet(self._tool_btn_qss(tp))
        for widget in (self._up_chk, self._down_chk):
            widget.setStyleSheet(
                f"QCheckBox {{ color: {tp['text']}; font-size: {fs(15)}px; }}")
        self._info.setStyleSheet(
            f"color: {tp['text_muted']}; font-size: {fs(theme_tokens.FONT['xs'])}px;")
        self._table.setStyleSheet(
            f"QTableWidget {{ background: {tp['canvas_deep']}; color: {tp['text']}; "
            f"gridline-color: {tp['border']}; font-size: {fs(15)}px; }}"
            f"QHeaderView::section {{ background: {tp['surface_raised']}; "
            f"color: {tp['text_muted']}; border: none; "
            f"border-right: 1px solid {tp['border']}; "
            f"border-bottom: 1px solid {tp['border']}; "
            f"padding: {scaled_size(2)}px 0; font-size: {fs(15)}px; }}"
            f"QTableWidget::item {{ text-align: center; }}")

    def help_rows(self):
        """「?」说明浮层用：当前图上每条线是什么（板块随选股结果变，只能动态给）。"""
        out = []
        for code, name, _color in self._drawn:
            row = {}
            for r in self._latest:
                if str(r.get("thscode") or "").upper() == code:
                    row = r
                    break
            fam = ccfg.FAMILY_LABELS.get(str(row.get("family") or ""), "")
            out.append((name, "%s板块 · 成分 %s 只 · 当日 %s" % (
                fam or "板块", row.get("members") or "--", _row_detail(row))))
        return out

    def help_hint(self):
        return ("曲线 = 板块内成分股涨跌幅的算术平均（等权，与官方板块指数同口径），"
                "0 为涨跌分界；红系=涨幅前 N、绿系=跌幅前 N。"
                "按「当日」列看排行，红涨绿跌；表内「累计」= 当前区间累计涨跌幅。"
                "停牌/无行情的成分按 0 计入；**上市首日的新股不计入**"
                "（它的涨跌幅是对发行价算的，官方指数同样不计）。")
