# -*- coding: utf-8 -*-
"""定时调度引擎。

基于 APScheduler，管理盘后数据同步、预筛选、盘中扫描等定时任务。
纯 Python，不依赖 PyQt，可被命令行或 UI 调用。
"""
import os
import time
import threading
import contextlib
from datetime import datetime, timedelta
from typing import Callable, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .scanner import Scanner
from .downloader import (DownloadEngine, try_acquire_download, release_download,
                         is_download_active, get_active_download_kind, register_download_finished,
                         _retry_failure_total, source_order_for)
from .push_engine import PushEngine
from .data_integrity import IntegrityEngine
from .data_gap import (GapState, REASON_DOWNLOAD_FAILED, REASON_MANUAL,
                       REASON_STALE_ON_PREFILTER, SEAL_OK, SEAL_PREFILTER_PENDING,
                       audit_clean, backoff_minutes, can_probe,
                       daily_success_used, dedupe_clean, has_gap,
                       in_probe_window, next_probe_at, seal_state,
                       should_skip_probe, MAX_PROBE_COUNT,
                       MAX_MINUTE_PROBE_COUNT)
from .task_registry import TaskRegistry, TASK_BUDGET, TASK_GATED_KINDS
from domain.strategy import Strategy
from domain.calendar import (is_trade_day, previous_trade_day,
                             calibrate_holidays, holiday_status)

def _settings_val(key, default=""):
    try:
        from PyQt5.QtCore import QSettings
        from engine.app_settings import INI_FORMAT, INI_PATH
        return QSettings(INI_PATH, INI_FORMAT).value(key, default)
    except Exception:
        return default
from data.provider import DataProvider

# 盘中推送「实时缺失」代码的日志内联阈值：≤N 只直接列出代码，>N 只只报数量
RT_MISSING_INLINE_MAX = 5


def _fg_date_text(date_text) -> str:
    """贪恐缓存日期 → 推送文案用的短日期：'20260916' → '09-16'。"""
    text = str(date_text or "")
    if len(text) == 8 and text.isdigit():
        return text[4:6] + "-" + text[6:8]
    return text or "未知日期"


def minute_periods_setting(default=(1, 15)):
    """后台分钟线下载周期（task/minute_download/periods，如 "1,15"）。

    仅接受 1 / 15，该设置应该至少保留一个周期；
    设置缺失或全部无效时回退到 default（保持旧行为）。
    """
    raw = _settings_val("task/minute_download/periods", "")
    out = []
    try:
        for part in str(raw or "").replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            val = int(part)
            if val in (1, 15) and val not in out:
                out.append(val)
    except Exception:
        out = []
    if not out:
        out = [p for p in default if p in (1, 15)]
    return tuple(out or (1,))


def _push_realtime_fail_reason(provider) -> str:
    """区分“数据源不支持实时行情”与“行情获取失败”，并带上多源兜底尝试轨迹。"""
    supports = getattr(provider, "supports_realtime", None)
    if callable(supports) and not supports():
        return "实时行情不可用：当前数据源不支持实时行情，请切换到 Mootdx/PyTdx"
    detail = ""
    try:
        report = provider.last_realtime_report() or {}
        trace = " → ".join("%s(%s)" % (a.get("source", "?"), a.get("status", "?"))
                           for a in (report.get("attempts") or []))
        if trace:
            detail = f"（多源尝试: {trace}）"
    except Exception:
        detail = ""
    return "实时行情不可用：获取失败（网络或服务异常）" + detail


def _realtime_source_note(provider) -> str:
    """实时行情来源说明（多源兜底链的落地源 + 覆盖只数），供日志与推送正文。"""
    try:
        report = provider.last_realtime_report() or {}
    except Exception:
        return ""
    src = report.get("source") or ""
    if not src:
        return ""
    server = (report.get("meta") or {}).get("server") or ""
    return ("实时行情源: %s%s, %d/%d 只"
            % (src, ("@" + server) if server else "",
               report.get("rows", 0), report.get("requested", 0)))


class TaskScheduler:
    """定时任务调度器。

    使用方式:
        sched = TaskScheduler(scanner, strategy, provider)
        sched.on_log = print
        sched.on_status = handle
        sched.start()
        sched.stop()
    """

    DEFAULT_POST_MARKET_HOUR = 15
    DEFAULT_POST_MARKET_MINUTE = 35
    DEFAULT_DATA_SYNC_HOUR = 15
    DEFAULT_DATA_SYNC_MINUTE = 30
    DEFAULT_PUSH_HOUR = 9
    DEFAULT_PUSH_MINUTE = 45
    TIMEZONE = "Asia/Shanghai"

    # 推送数据就绪闸门（详见 docs/plan-push-data-readiness.md）
    PUSH_READY_SOFT_S = 120.0       # 触发降级判定的时间点
    PUSH_READY_HARD_S = 300.0       # 最小集合补齐等待上限
    PUSH_READY_MIN_COVERAGE = 0.70  # 照推所需最低覆盖率
    PUSH_READY_POLL_S = 5.0         # 覆盖度轮询间隔
    PUSH_WINDOW_END = 1500          # 超过该时刻（HHMM）不再推送/补推

    def __init__(
        self,
        scanner: Scanner,
        strategy: Strategy,
        provider: DataProvider,
        data_dir: str = "",
        registry=None,
    ):
        self.scanner = scanner
        self.strategy = strategy
        self.provider = provider
        self.data_dir = data_dir
        # 任务注册表（主窗口传入同一实例，门控/退出保护共用；未传则自建）
        self._registry = registry if registry is not None else TaskRegistry()
        self._heartbeat_interval = 15.0

        # 回调
        self.on_log: Optional[Callable] = None
        self.on_status: Optional[Callable] = None
        self.on_signals: Optional[Callable] = None
        self.on_data_sync_done: Optional[Callable] = None

        # 统一下载引擎
        self.downloader: Optional[DownloadEngine] = None
        if data_dir:
            self.downloader = DownloadEngine(
                data_dir,
                on_log=self._emit_log,
                on_progress=self._on_download_progress,
                source_order=source_order_for(_settings_val("data_source", "TDX")),
            )

        # 推送引擎（由主窗口注入 tokens）
        self.pusher: Optional[PushEngine] = PushEngine()
        self._fg_engine = None
        self._fg_live_cache = None    # 实时贪恐带时限缓存（set_fg_engine 时建）

        # 策略推送调度（按时间分组）
        self._push_schedule: list = []  # [{strategy, hour, minute, enabled}, ...]
        self._push_schedule_loaded: bool = False
        self._push_strategies: dict = {}  # strategy_name -> Strategy instance

        self._data_sync_hour = self.DEFAULT_DATA_SYNC_HOUR
        self._data_sync_minute = self.DEFAULT_DATA_SYNC_MINUTE
        self._post_market_hour = self.DEFAULT_POST_MARKET_HOUR
        self._post_market_minute = self.DEFAULT_POST_MARKET_MINUTE
        # APScheduler
        self._sched: Optional[BackgroundScheduler] = None
        self._running = False
        self._active_tasks: dict = {}  # 正在执行的任务名 -> 计数（供退出等待）
        self._dl_progress_pct: int = -1
        self._minute_progress_pct: int = -1

        # 推送数据就绪闸门 / 补推状态（第 2 批）
        self._push_priority: bool = False   # 推送优先：期间分钟线让路（第 4 批接入）
        self._push_priority_depth: int = 0  # 推送优先窗口嵌套计数（可重入）
        self._push_retry_done: set = set()  # 已补推过的 (日期, 时刻)，防重复
        self._push_retry_date: str = ""
        self._dl_session_depth: int = 0     # 本实例持有全局下载会话的嵌套层数

        # 分钟线让路状态（第 4 批，详见 docs/plan-push-data-readiness.md §5 E）：
        # 推送优先期间不启动/中断运行中的分钟线，推送（含降级/跳过）结束后补跑一次；
        # 审查/去重仍排在分钟线之后（与“审查去重要放在分钟线后面”的既有口径一致）。
        self._minute_running: bool = False      # 调度器路径的分钟线任务正在跑
        self._minute_deferred: bool = False     # 需在推送结束后补跑分钟线
        self._minute_deferred_ui: bool = False  # 补跑交给 UI 后台线程（而非调度器路径）
        # 让路记账用「epoch 只增不清」避免与运行中任务收尾竞态：
        #   _minute_run_epoch  每次真正开跑 +1
        #   _minute_abort_epoch 每次发起中断 +1
        # 判定“本次运行期间被中断” = abort_epoch >= run_epoch（见 _job_minute_download）
        self._minute_run_epoch: int = 0
        self._minute_abort_epoch: int = 0
        self._push_abort_epoch_at_entry: int = 0
        # 主窗口注入的钩子：中断/补跑 UI 后台分钟线线程（无 UI 时保持 None）
        self.minute_abort_hook: Optional[Callable] = None
        self.minute_resume_hook: Optional[Callable] = None

        # 选股范围配置（主窗口通过 set_prefixes/set_st_filter 同步）
        self._prefixes: list = ["60", "00", "30", "68"]
        self._exclude_st: bool = True
        self._exclude_xst: bool = True

        # 每个任务的策略名称映射（主窗口同步）
        self._task_strategies: dict = {}  # {"post_market": "上影线战法V5", ...}

        # 独立任务开关
        self.task_enabled = {
            "data_sync":    True,
            "post_market":  True,
        }
        self.task_enabled["minute_download"] = bool(_settings_val("task/minute_download/enabled", False))

        # 今日预筛选是否已完成（防重复）
        self._post_market_ran_date: str = ""
        # 今日分钟线同步是否已完成（防日线 skip/成功/手动路径重复全市场下载）
        self._minute_ran_date: str = ""

        # 数据缺口自愈状态（第 2 批，见 docs/plan-data-selfheal.md §5）：
        # 缺口驱动的按需探测（无缺口不占调度），探测任务 id 固定便于重排/取消。
        self._data_gap = GapState()
        self._data_gap_job_id: str = "data_gap_probe"

        # 分钟线自愈状态（第 4 批，见 docs/plan-data-selfheal.md §15）：
        # 日线达标后若分钟线仍未补齐（或今日没跑过），登记待补并按退避重试，
        # 额度 MAX_MINUTE_PROBE_COUNT 次；补齐即清标记并取消补偿任务。
        self._minute_selfheal_pending: str = ""
        self._minute_selfheal_attempts: int = 0
        self._minute_selfheal_job_id: str = "minute_selfheal_probe"

        # 任务状态
        self.task_status = {
            "strategy_push": {"last_run": None, "last_result": None, "error": None},
            "data_sync":    {"last_run": None, "last_result": None, "error": None},
            "post_market":  {"last_run": None, "last_result": None, "error": None},
            "minute_download": {"last_run": None, "last_result": None, "error": None},
        }

    # ═══════════════ 生命周期 ═══════════════

    def start(self):
        if self._running:
            return

        self._sched = BackgroundScheduler(
            timezone=self.TIMEZONE,
            job_defaults={"misfire_grace_time": 300, "coalesce": True},
        )

        self._register_strategy_pushes()
        if self.task_enabled.get("data_sync", True):
            self._register_data_sync()
        if self.task_enabled.get("post_market", True):
            self._register_post_market()
        self._register_holiday_check()

        self._sched.start()
        self._running = True

        # 重启前登记的缺口（如设置变更触发 restart）不会自带定时任务，重新排一次；
        # 无缺口时零开销。
        if getattr(self, "_data_gap", None) is not None and self._data_gap.gap:
            self._schedule_data_gap_probe()

        jobs = [j for j in self._sched.get_jobs()]
        self._emit_log(f"[Scheduler] 已启动，{len(jobs)} 个定时任务就绪")

    def stop(self):
        if self._sched and self._running:
            self.abort_running_downloads()
            self._sched.shutdown(wait=False)
            self._running = False
            self._emit_log("[Scheduler] 已停止")

    def abort_running_downloads(self):
        """中止正在运行的下载任务（退出/停止时调用；引擎 abort 后有界退出）。"""
        for eng in (self.downloader, getattr(self, "minute_downloader", None)):
            if eng is not None:
                try:
                    eng.abort()
                except Exception:
                    pass

    def wait_tasks(self, timeout: float = 20.0):
        """等待正在运行的任务结束（abort 后下载有界，通常秒级）。"""
        deadline = time.time() + timeout
        while self._active_tasks and time.time() < deadline:
            time.sleep(0.1)

    def _run_task(self, name: str, fn: Callable):
        """在任务入口登记运行状态（同名可嵌套/并发，按计数等待）。"""
        self._active_tasks[name] = self._active_tasks.get(name, 0) + 1
        try:
            fn()
        finally:
            count = self._active_tasks.get(name, 0) - 1
            if count <= 0:
                self._active_tasks.pop(name, None)
            else:
                self._active_tasks[name] = count

    def _run_task_gated(self, key: str, name: str, kind: str, weight: int, fn: Callable,
                        date_sensitive: bool = False, max_defer_s: int = 1800,
                        retry_s: int = 300, first_try: float = None):
        """定时/手动任务入口：注册表配额门控 + 资源忙顺延 + 跨日丢弃。

        key: _active_tasks/task_status 内部键（如 data_sync）；
        name: 注册表显示名，须与 UI 登记名一致（同名在跑时直接执行，避免双重门控）。
        """
        if first_try is None:
            first_try = time.time()
        if date_sensitive and self._cross_day(first_try):
            self._emit_log(f"[Scheduler] {name} 顺延跨日，本次跳过")
            return
        # 同名任务已在跑（UI 已登记）→ 直接执行，避免双重门控
        if any(t["name"] == name for t in self._registry.active()):
            self._run_task(key, fn)
            return
        token = self._registry.try_acquire(
            name, kind=kind, weight=weight,
            budget=TASK_BUDGET, gated_kinds=TASK_GATED_KINDS)
        if token is not None:
            stop_event = threading.Event()
            heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(token, stop_event),
                daemon=True,
            )
            heartbeat_thread.start()
            try:
                self._run_task(key, fn)
            finally:
                stop_event.set()
                heartbeat_thread.join(timeout=1.0)
                self._registry.unregister(token)
            return
            # return
        # 配额不足 → 顺延重试（最长 max_defer_s）
        if time.time() - first_try >= max_defer_s:
            self._emit_log(f"[Scheduler] {name} 已顺延超时（>{max_defer_s // 60} 分钟），本次跳过")
            return
        if self._sched is None:
            self._emit_log(f"[Scheduler] {name} 资源忙且调度器未启动，本次跳过")
            return
        run_at = time.time() + retry_s
        self._emit_log(f"[Scheduler] {name} 资源忙，{retry_s // 60} 分钟后顺延重试")
        self._sched.add_job(
            lambda: self._run_task_gated(
                key, name, kind, weight, fn,
                date_sensitive=date_sensitive, max_defer_s=max_defer_s,
                retry_s=retry_s, first_try=first_try),
            "date", run_date=datetime.fromtimestamp(run_at),
            misfire_grace_time=60,
        )


    def _heartbeat_loop(self, token, stop_event):
        """Keep registry heartbeat alive while a scheduler task holds its token."""
        while not stop_event.wait(self._heartbeat_interval):
            self._registry.heartbeat(token)
    def _cross_day(self, ts: float) -> bool:
        """顺延后的执行时刻是否已跨日（当日语义任务应丢弃）。"""
        return (datetime.fromtimestamp(ts).strftime("%Y%m%d")
                != datetime.now().strftime("%Y%m%d"))

    def restart(self):
        """重启调度器（设置变更后调用）。"""
        was_running = self._running
        self.stop()
        if was_running:
            self.start()

    @property
    def is_running(self) -> bool:
        return self._running

    def list_jobs(self) -> list:
        if not self._sched:
            return []
        return [
            {"id": j.id, "name": j.name, "next": str(j.next_run_time)}
            for j in self._sched.get_jobs()
        ]

    # ═══════════════ 任务注册 ═══════════════

    def set_prefixes(self, prefixes: list):
        if prefixes:
            self._prefixes = list(prefixes)

    def set_task_strategy(self, task_id: str, strategy_name: str):
        """设置某个任务使用的策略。"""
        self._task_strategies[task_id] = strategy_name

    def _get_strategy_for(self, task_id: str) -> Strategy:
        """获取任务对应的策略实例，未设置则回退默认。"""
        return self.strategy  # 暂用默认，主窗口会通过 set_task_strategy 同步

    def set_data_sync_time(self, hour: int, minute: int):
        self._data_sync_hour = hour
        self._data_sync_minute = minute

    def set_post_market_time(self, hour: int, minute: int):
        self._post_market_hour = hour
        self._post_market_minute = minute

    def set_pusher_tokens(self, tokens_raw: str):
        """从 QSettings JSON 字符串加载推送 tokens。"""
        self.pusher.load(tokens_raw)

    def set_pusher_charts(self, image_host=None, renderer=None, enabled=True):
        """注入推送配图能力：图片上传服务 + 出图函数（GDI 离屏绘制，可在推送线程直接调用）。

        日线数据与复权口径取调度器自身的 provider/scanner，保证与选股一致；
        任一依赖缺失时推送自动退回纯文字，不影响发送。
        """
        self.pusher.set_chart_context(self.provider,
                                      self._pusher_chart_adj_mode())
        self.pusher.set_image_host(image_host)
        self.pusher.set_chart_renderer(renderer)
        self.pusher.image_enabled = bool(enabled)

    def _pusher_chart_adj_mode(self) -> str:
        """推送K线复权口径：图上会并入实时当日柱，故与盘中扫描同规则（后复权降级前复权）。"""
        adj = getattr(self.scanner, "_adj_mode", "none")
        effective = getattr(self.scanner, "_effective_adj_mode", None)
        if callable(effective):
            try:
                adj = effective(True)
            except Exception:
                pass
        return adj

    def set_fg_engine(self, engine):
        """注入贪恐指数引擎，供推送内容附带当前指数。

        同时建一个带时限的实时缓存（engine.fear_greed.LiveIndexCache）：
        推送只允许等它几秒。之前是同步直调 live_index，一次网络阻塞就把
        推送推迟了 80 秒（14:30:05 命中 → 14:31:30 才发 HTTP）。
        """
        self._fg_engine = engine
        if engine:
            # 惰性导入：fear_greed 标注为「可回滚」实验模块，模块级导入会让摘掉它时
            # 整个调度器起不来（同 set_emotion_engine 对 EmotionService 的处理）。
            from .fear_greed import LiveIndexCache
            self._fg_live_cache = LiveIndexCache(engine, log=self._emit_log)
        else:
            self._fg_live_cache = None

    def set_emotion_engine(self, engine):
        """注入贪恐指数 V2（EmotionEngine 或 EmotionService）：推送顶部改用 V2 当日值。

        用户口径（2026-09-21）：推送里的贪恐行换成 V2 当日值（盘中放当日的盘中口径）。
        不注入 = 完全保持现状；V1 引擎与实现一律不动，V2 不出值时原样回退 V1 文案。
        """
        service = engine
        if engine is not None and not hasattr(engine, "push_line"):
            try:
                from engine.emotion.service import EmotionService
                service = EmotionService(engine, provider=self.provider,
                                         tdx_path=self.data_dir or "",
                                         log=self._emit_log)
            except Exception as e:
                self._emit_log(f"[贪恐V2] 服务初始化失败（推送回退 V1 文案）: {e}")
                service = None
        self._emotion_engine = engine
        self._emotion_service = service

    def _prewarm_emotion(self):
        """盘中贪恐 V2 预热：与本次扫描并行算，推送时就不必等它。失败只记日志。"""
        cache = getattr(getattr(self, "_emotion_service", None), "intraday_cache", None)
        if cache is None:
            return
        try:
            if cache.prewarm():
                self._emit_log("[贪恐V2] 盘中值已转后台预热（与本次扫描并行）")
        except Exception as e:
            self._emit_log(f"[贪恐V2] 预热失败（忽略）: {e}")

    def set_st_filter(self, exclude_st: bool, exclude_xst: bool):

        self._exclude_st = exclude_st
        self._exclude_xst = exclude_xst

    def _build_fg_push_line(self) -> str:
        """生成推送顶部的贪恐指数行。

        口径（2026-09-21 起）：优先「贪恐指数 V2」的当日值（盘中＝实时口径、盘后＝当日
        收盘口径，见 engine/emotion/service.py::push_line）；V2 不可用时原样回退 V1
        文案（_build_fg_push_line_v1，逻辑与历史完全一致，V1 引擎零改动）。
        """
        line = self._build_emotion_push_line()
        if line:
            return line
        return self._build_fg_push_line_v1()

    def _build_emotion_push_line(self) -> str:
        """贪恐 V2 推送行；未注入 V2 / 算不出值时返回 ""（由调用方回退 V1）。"""
        service = getattr(self, "_emotion_service", None)
        if service is None:
            return ""
        try:
            return service.push_line() or ""
        except Exception as e:
            self._emit_log(f"[贪恐V2] 推送行计算失败（回退 V1 文案）: {e}")
            return ""

    def _build_fg_push_line_v1(self) -> str:
        """生成推送顶部的贪恐指数行（V1 口径，保留为回退路径）。

        盘中优先实时指数（走带时限缓存，最多等几秒；算不完就用上一份快照），
        盘后或实时不可用则回退盘后缓存。文案必须标出数据来源与日期
        ——「实时 / 实时快照 HH:MM:SS / 缓存 MM-DD 收盘」：光看数字分不出新旧，
        历史上出现过把上一交易日的缓存值当实时值的情况。
        """
        fg = getattr(self, "_fg_engine", None)
        if fg is None:
            return ""
        now = datetime.now()
        in_session = is_trade_day(now) and 925 <= now.hour * 100 + now.minute <= 1505
        today_text = now.strftime("%Y%m%d")
        result, tag = None, ""
        if in_session:
            result, tag = self._read_fg_live(fg)
        if result is None:                      # 盘后 / 实时不可用 → 盘后缓存
            result = fg.latest_cached()
            tag = ""
        if not result or result.get("value") is None:
            return ""
        value = int(round(float(result.get("value", 0))))
        label = str(result.get("label", ""))
        date_text = str(result.get("date", ""))
        advice = {
            "极度恐惧": "注意超跌机会",
            "恐惧": "偏谨慎，等待止跌信号",
            "中性": "趋势不明朗",
            "贪婪": "情绪偏热，注意节奏",
            "极度贪婪": "注意追高风险",
        }.get(label, "")
        if not tag:                             # 盘后缓存：按日期标新旧
            tag = ("缓存 收盘" if date_text == today_text
                   else "缓存 %s 收盘" % _fg_date_text(date_text))
        prefix = "当日贪恐指数" if date_text == today_text else "最近贪恐指数"
        return f"{prefix}（{tag}）：{value}，{label}，{advice}"

    def _read_fg_live(self, fg):
        """取实时贪恐 → (result|None, 来源标签)；带时限，绝不长时间阻塞推送。

        有缓存包装器时走它（最多等几秒）；没有（老注入/测试桩）才退回直调。
        """
        cache = getattr(self, "_fg_live_cache", None)
        if cache is None:
            try:
                result = fg.live_index()
            except Exception as e:
                self._emit_log(f"[贪恐] 实时计算失败: {e}")
                return None, ""
            return (result, "实时") if result else (None, "")
        try:
            result, fresh = cache.get()
        except Exception as e:
            self._emit_log(f"[贪恐] 实时计算失败: {e}")
            return None, ""
        if not result:
            return None, ""
        if fresh:
            return result, "实时"
        stamp = str(result.get("fetched_at", "") or "")
        return result, ("实时快照 " + stamp) if stamp else "实时快照"

    def _log_push_timing(self, title: str, fg_s: float, send_s: float,
                         ok: int, hit_total: int):
        """推送耗时明细：进界面/当日日志，并追加一行到 logs/push.log。

        为什么单独一个文件：当日日志按「启动次数」分文件，事后常常找不到那一刻的
        现场（14:30 那次推送的日志就没能留住）；push.log 每次推送追加一行、含各阶段
        秒数，便于把慢推送精确定位到秒。写入失败只提示，不影响推送本身。
        """
        detail = ""
        timing = getattr(self.pusher, "last_timing", None)
        if isinstance(timing, dict) and timing:
            detail = " / 配图 %.2fs(%d 张)" % (float(timing.get("charts_s", 0.0) or 0.0),
                                              int(timing.get("images", 0) or 0))
        self._emit_log("[推送] 耗时: 贪恐行 %.2fs / 发送 %.2fs%s" % (fg_s, send_s, detail))
        line = ("[%s] %s | 贪恐行 %.2fs | 发送 %.2fs%s | 成功 %s 渠道 / %d 只"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), title,
                   fg_s, send_s, detail, ok, hit_total))
        try:
            from config import LOG_DIR
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(os.path.join(str(LOG_DIR), "push.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            self._emit_log(f"[推送] 计时日志写入失败（忽略）: {e}")

    def check_data_freshness(self) -> dict:
        result = {"is_fresh": True, "missing": 0, "local_date": "",
                  "target_date": "", "syncing": False}
        if self.downloader is None:
            return result
        ds_status = self.task_status.get("data_sync", {})
        if ds_status.get("status") == "running":
            result["syncing"] = True
            result["is_fresh"] = False
            return result
        try:
            info = self.downloader.scan_local()
            result["local_date"] = info.get("latest", "")
            result["target_date"] = info.get("target", "")
            result["missing"] = self.downloader.calc_missing_days(
                result["local_date"], result["target_date"])
            result["is_fresh"] = result["missing"] == 0
        except Exception:
            pass
        return result

    # ═══════════════ 数据就绪闸门（推送 / 盘后预筛选共用） ═══════════════

    def push_data_target(self, now=None) -> str:
        """数据基准日：最近一个应已收盘并可下载的交易日。

        盘中不存在“当日日线”（当日靠实时快照确认），所以推送只需名单覆盖到
        上一交易日；该口径与启动自检、盘后预筛选一致（domain.calendar）。
        """
        from domain.calendar import needed_data_date
        return needed_data_date(now or datetime.now())

    @staticmethod
    def _past_push_window(now=None) -> bool:
        """是否已越过当日推送窗口（>15:00 不再推送/补推，交给盘后链路）。"""
        now = now or datetime.now()
        return now.hour * 100 + now.minute > TaskScheduler.PUSH_WINDOW_END

    def _market_state(self, target: str) -> dict:
        """全市场日线就绪状态（沿用 check_data_freshness 的容错口径）。

        只要求“全市场最新日 >= target”，不要求每只都到齐——个别停牌股票永远
        到不了目标日，用逐只要求会把盘后预筛选永久卡住。
        """
        if self.downloader is None:
            return {"ok": False, "latest": "", "missing": -1}
        try:
            info = self.downloader.scan_local(target)
            latest = str(info.get("latest") or "")
            missing = self.downloader.calc_missing_days(latest, target)
        except Exception as e:
            self._emit_log(f"[数据就绪] 本地状态读取失败: {e}")
            return {"ok": False, "latest": "", "missing": -1}
        ok = bool(latest) and latest != "无数据" and missing == 0
        return {"ok": ok, "latest": latest, "missing": missing}

    def _cover_codes(self, codes, target: str) -> dict:
        """调用 provider 的子集覆盖校验（返回 TdxProvider.cover_codes 结构）。"""
        fallback = {"ok": False, "target": target, "total": len(codes or []),
                    "covered": 0, "coverage": 0.0, "no_file": [],
                    "missing": list(codes or []), "gap": [], "gap_detail": {},
                    "factor_missing": [], "not_ready": list(codes or []),
                    "covered_codes": []}
        fn = getattr(self.provider, "cover_codes", None)
        if not callable(fn):
            fallback["reason"] = "provider 不支持覆盖校验"
            return fallback
        try:
            return fn(codes, target)
        except Exception as e:
            self._emit_log(f"[数据就绪] 覆盖校验异常: {e}")
            fallback["reason"] = f"覆盖校验异常: {e}"
            return fallback

    def ensure_market_data_ready(self, target: str = "") -> dict:
        """确保全市场日线补齐到 target（盘后预筛选/定时维护用）。

        返回 {"ok", "target", "latest", "missing", "reason", "downloaded"}。
        - 已就绪 → 直接 ok
        - 本调用链已持有下载会话（数据刚下过）→ 不重复下载，按现状返回
        - 否则抢全局下载锁跑一次 smart_download 增量补齐
        """
        target = target or self.push_data_target()
        if self.downloader is None:
            return {"ok": False, "target": target, "latest": "", "missing": -1,
                    "reason": "下载引擎未初始化", "downloaded": 0}
        self._invalidate_provider_cache()
        st = self._market_state(target)
        if st["ok"]:
            return {"ok": True, "target": target, "latest": st["latest"],
                    "missing": 0, "reason": "", "downloaded": 0}
        if self._dl_session_depth > 0:
            return {"ok": False, "target": target, "latest": st["latest"],
                    "missing": st["missing"], "downloaded": 0,
                    "reason": f"数据仍落后（最新 {st['latest']}，目标 {target}）："
                              f"本次调用链刚下过载，不重复下载"}
        if is_download_active():
            deadline = time.time() + 30.0
            while is_download_active() and time.time() < deadline:
                time.sleep(1.0)
            if is_download_active():
                return {"ok": False, "target": target, "latest": st["latest"],
                        "missing": st["missing"], "downloaded": 0,
                        "reason": "另有下载会话在进行，稍后重试"}
        if not try_acquire_download():
            return {"ok": False, "target": target, "latest": st["latest"],
                    "missing": st["missing"], "downloaded": 0,
                    "reason": "未能获取下载会话"}
        downloaded = 0
        try:
            res = self.downloader.smart_download("", target)
            downloaded = int((res or {}).get("downloaded", 0) or 0)
            self._emit_log(
                f"[数据就绪] 补齐到 {target}: 模式 {(res or {}).get('mode')}, "
                f"新增 {downloaded}, 失败 {(res or {}).get('failed', 0)}")
        except Exception as e:
            self._emit_log(f"[数据就绪] 补齐异常: {e}")
            return {"ok": False, "target": target, "latest": st["latest"],
                    "missing": st["missing"], "downloaded": downloaded,
                    "reason": f"补齐异常: {e}"}
        finally:
            release_download()
            self._invalidate_provider_cache()
        st2 = self._market_state(target)
        return {"ok": st2["ok"], "target": target, "latest": st2["latest"],
                "missing": st2["missing"], "downloaded": downloaded,
                "reason": "" if st2["ok"] else
                          f"补齐后仍落后（最新 {st2['latest']}，目标 {target}）"}

    def _fill_subset(self, codes, target: str):
        """只补观察名单（最小集合）：抢不到下载锁就不抢，交由轮询等待。"""
        if self.downloader is None:
            return
        if self._dl_session_depth > 0:
            return
        if is_download_active():
            self._emit_log("[策略推送] 已有下载会话在跑，等它写盘后按最小集合复查")
            return
        fn = getattr(self.downloader, "smart_download_subset", None)
        if not callable(fn):
            return
        if not try_acquire_download():
            return
        self._dl_session_depth += 1
        try:
            res = fn(codes, target) or {}
            self._emit_log(
                f"[策略推送] 最小集合补齐: 模式 {res.get('mode')}, "
                f"需补 {res.get('behind')} 只, 成功 {res.get('downloaded')}, "
                f"失败 {res.get('failed')}, 仍落后 {len(res.get('still_behind') or [])}")
        except Exception as e:
            self._emit_log(f"[策略推送] 最小集合补齐异常: {e}")
        finally:
            self._dl_session_depth -= 1
            release_download()
            # 写盘后必须失效 provider 缓存，否则下一次覆盖校验读到旧值
            self._invalidate_provider_cache()

    def _wait_subset_ready(self, codes, target: str, started: float) -> dict:
        """轮询最小集合覆盖度：达标立即返回；到软/硬时限或越过 15:00 也返回。"""
        soft = started + self.PUSH_READY_SOFT_S
        hard = started + self.PUSH_READY_HARD_S
        while True:
            cov = self._cover_codes(codes, target)
            if cov.get("ok"):
                return cov
            now = time.time()
            if now >= hard:
                return cov
            if (now >= soft
                    and float(cov.get("coverage") or 0.0) >= self.PUSH_READY_MIN_COVERAGE):
                # 覆盖已够照推门槛：不空耗完 5 分钟
                return cov
            if self._past_push_window():
                return cov
            time.sleep(self.PUSH_READY_POLL_S)

    def _gate_result(self, result: dict, cov: dict, started: float) -> dict:
        """把覆盖校验结果折算成闸门结论（ready / degraded / skipped）。"""
        coverage = float(cov.get("coverage") or 0.0)
        not_ready = list(cov.get("not_ready") or [])
        result["coverage"] = coverage
        result["covered"] = int(cov.get("covered") or 0)
        result["total"] = int(cov.get("total") or 0)
        result["not_ready"] = not_ready
        result["ready_codes"] = list(cov.get("covered_codes") or [])
        result["waited"] = round(time.time() - started, 1)
        if self._past_push_window():
            # 越过 15:00：无论覆盖如何都不再推（当日日线马上落地，交给盘后链路）
            result["state"] = "skipped"
            result["reason"] = "已越过 15:00，本次不推（交给盘后链路）"
            return result
        if cov.get("ok"):
            result["state"] = "ready"
            return result
        if coverage >= self.PUSH_READY_MIN_COVERAGE:
            result["state"] = "degraded"
            result["reason"] = (f"覆盖 {result['covered']}/{result['total']}"
                                f"（缺 {len(not_ready)} 只已剔除）")
        else:
            result["state"] = "skipped"
            result["reason"] = (f"数据不足：仅覆盖 {result['covered']}/{result['total']}"
                                f"（{coverage:.0%} < {self.PUSH_READY_MIN_COVERAGE:.0%}）")
        return result

    def ensure_push_data_ready(self, codes, target: str = "") -> dict:
        """推送前闸门：只保证名单（最小集合）覆盖到基准日，不等待全市场。

        正常路径 <60s：校验 → 只补名单内股票 → 达标立即放行。
        返回 {"state", "target", "coverage", "covered", "total", "ready_codes",
              "not_ready", "waited", "reason"}；state 含义：
          ready    全部就绪 → 正常推送
          degraded 覆盖 >= PUSH_READY_MIN_COVERAGE → 照推，剔除未覆盖股票并标注
          skipped  覆盖不足 / 越过 15:00 → 本次不推（由调用方安排补推）
        """
        target = target or self.push_data_target()
        result = {"state": "ready", "target": target, "coverage": 0.0,
                  "covered": 0, "total": 0, "ready_codes": [],
                  "not_ready": [], "waited": 0.0, "reason": ""}
        uniq, seen = [], set()
        for c in (codes or []):
            cd = str(c or "").strip()
            if cd and cd not in seen:
                seen.add(cd)
                uniq.append(cd)
        if not uniq:
            result["state"] = "skipped"
            result["reason"] = "候选为空"
            return result

        started = time.time()
        self._invalidate_provider_cache()
        cov = self._cover_codes(uniq, target)
        if cov.get("ok"):
            return self._gate_result(result, cov, started)

        self._emit_log(
            f"[策略推送] 数据未就绪：{cov.get('covered', 0)}/{cov.get('total', len(uniq))} "
            f"覆盖 {target}，按最小集合补齐 {len(uniq)} 只...")
        # 推送优先窗口：分钟线让路（不启动/中断运行中的），窗口可嵌套
        with self._push_priority_scope():
            self._fill_subset(uniq, target)
            cov = self._wait_subset_ready(uniq, target, started)
        return self._gate_result(result, cov, started)

    # ── 分钟线让路（第 4 批，详见 docs/plan-push-data-readiness.md §5 E） ──

    @contextlib.contextmanager
    def _push_priority_scope(self):
        """推送优先窗口：期间分钟线不启动/不抢跑（可嵌套）。

        中断“正在运行”的分钟线由 `_job_strategy_push` 在确认本次真会推送后再调
        `abort_minute_download()`，避免非交易时段的空跑也去打断分钟线。
        """
        self._push_priority_depth = getattr(self, "_push_priority_depth", 0) + 1
        if self._push_priority_depth == 1:
            # 记录进入窗口时的中断计数：窗口内计数变大 = 本次推送确实打断过分钟线
            self._push_abort_epoch_at_entry = getattr(self, "_minute_abort_epoch", 0)
        self._push_priority = True
        try:
            yield
        finally:
            self._push_priority_depth = max(0, self._push_priority_depth - 1)
            if self._push_priority_depth == 0:
                self._push_priority = False

    def _run_push_priority(self, fn: Callable):
        """在推送优先窗口内执行一次推送；ready/degraded/skipped 都要补跑分钟线。"""
        try:
            with self._push_priority_scope():
                fn()
        finally:
            self._resume_minute_after_push()

    def abort_minute_download(self) -> bool:
        """中断正在跑的分钟线下载（调度器路径 + UI 后台路径），返回是否命中。"""
        hit = False
        if getattr(self, "_minute_running", False):
            eng = getattr(self, "minute_downloader", None)
            if eng is not None:
                try:
                    eng.abort()
                    self._minute_abort_epoch += 1   # 只增不清，运行中的任务自会比对
                    hit = True
                except Exception:
                    pass
        hook = getattr(self, "minute_abort_hook", None)
        if callable(hook):
            try:
                if hook():
                    self._minute_deferred = True
                    self._minute_deferred_ui = True
                    hit = True
            except Exception:
                pass
        if hit:
            self._emit_log("[推送优先] 分钟线让路：已中断运行中的分钟线，推送结束后自动补跑")
        return hit

    def _resume_minute_after_push(self):
        """推送（含降级/跳过）结束后补跑被让路的分钟线，审查/去重仍排在其后。

        顺序很关键：被中断的分钟任务在收尾时才会写 `_minute_ran_date`，
        所以必须**先等它退出**、再清“今日已跑”，否则它后写的今天日期会把补跑挡掉
        （属批次 4 首版实测发现的竞态，见 docs/plan-push-data-readiness.md §12）。
        """
        aborted = (getattr(self, "_minute_abort_epoch", 0)
                   > getattr(self, "_push_abort_epoch_at_entry", 0))
        via_ui = bool(getattr(self, "_minute_deferred_ui", False))
        if not (getattr(self, "_minute_deferred", False) or via_ui or aborted):
            return
        if not self.task_enabled.get("minute_download", False):
            self._minute_deferred = False
            self._minute_deferred_ui = False
            return
        if via_ui:
            self._minute_deferred = False
            self._minute_deferred_ui = False
            self._minute_ran_date = ""
            hook = getattr(self, "minute_resume_hook", None)
            if callable(hook):
                try:
                    if hook():
                        self._emit_log("[推送优先] 推送结束，分钟线补跑已交给后台任务")
                        return
                except Exception as e:
                    self._emit_log(f"[推送优先] 分钟线补跑交后台失败: {e}")
        # 调度器路径：先等被中断的任务退出（有界），再清“今日已跑”并补跑
        deadline = time.time() + 30.0
        while getattr(self, "_minute_running", False) and time.time() < deadline:
            time.sleep(0.2)
        self._minute_deferred = False
        self._minute_deferred_ui = False
        if getattr(self, "_minute_running", False):
            self._minute_deferred = True   # 仍在退出：留给下一次分钟线触发补跑
            self._emit_log("[推送优先] 分钟线任务仍在退出，补跑顺延")
            return
        self._minute_ran_date = ""         # 让路的这次不能算“今日已跑”
        self._emit_log("[推送优先] 推送结束，开始补跑分钟线...")
        self._ensure_minute_download()
        self._run_post_download_audit()

    def _minute_let_way_note(self) -> str:
        """推送正文用：本次是否让分钟线让过路（便于盘中核对分钟线没抢跑）。"""
        if (getattr(self, "_minute_deferred", False)
                or getattr(self, "_minute_deferred_ui", False)):
            return "⏸ 分钟线：本次让路（推送结束后自动补跑，审查/去重在其后）"
        return ""

    def run_deferred_push(self, hour: int, minute: int):
        """补推入口：越过 15:00 直接放弃（盘后不做推送）。"""
        if self._past_push_window():
            self._emit_log("[策略推送] 补推时已过 15:00，放弃（交给盘后链路）")
            return
        self._run_push_priority(
            lambda: self._job_strategy_push(hour, minute, notify=False))

    def _defer_push_retry(self, hour: int, minute: int, delay_s: int = 60) -> bool:
        """本次未推（数据/行情不就绪）：延后补推一次，同一时刻当日只补一次。"""
        today = datetime.now().strftime("%Y%m%d")
        if self._push_retry_date != today:
            self._push_retry_date = today
            self._push_retry_done.clear()
        key = f"{today}-{hour:02d}{minute:02d}"
        if key in self._push_retry_done:
            self._emit_log(f"[策略推送] {hour:02d}:{minute:02d} 当日已补推过，不再重复")
            return False
        self._push_retry_done.add(key)
        if self._sched is None:
            self._emit_log("[策略推送] 调度器未运行，无法安排补推")
            return False
        try:
            run_at = datetime.fromtimestamp(time.time() + delay_s)
            self._sched.add_job(
                lambda: self.run_deferred_push(hour, minute),
                "date", run_date=run_at, misfire_grace_time=120,
                id=f"push_retry_{hour:02d}{minute:02d}", replace_existing=True,
            )
            self._emit_log(f"[策略推送] 已安排 {delay_s}s 后补推一次")
            return True
        except Exception as e:
            self._emit_log(f"[策略推送] 补推安排失败: {e}")
            return False

    def run_partial_retry(self, hour: int, minute: int):
        """缺票补扫入口：越过 15:00 放弃；只重扫+重归档，不重复推送（send=False）。"""
        if self._past_push_window():
            self._emit_log("[策略推送] 补扫时已过 15:00，放弃（交给盘后链路）")
            return
        self._run_push_priority(
            lambda: self._job_strategy_push(hour, minute, notify=False, send=False))

    def _schedule_partial_retry(self, hour: int, minute: int, delay_s: int = 120) -> bool:
        """安排缺票补扫：同一时刻当日只补一次（复用 _push_retry_done 去重）。"""
        today = datetime.now().strftime("%Y%m%d")
        if self._push_retry_date != today:
            self._push_retry_date = today
            self._push_retry_done.clear()
        key = f"partial-{today}-{hour:02d}{minute:02d}"
        if key in self._push_retry_done:
            return False
        self._push_retry_done.add(key)
        if self._sched is None:
            return False
        try:
            run_at = datetime.fromtimestamp(time.time() + delay_s)
            self._sched.add_job(
                lambda: self.run_partial_retry(hour, minute),
                "date", run_date=run_at, misfire_grace_time=120,
                id=f"partial_retry_{hour:02d}{minute:02d}", replace_existing=True)
            self._emit_log(f"[策略推送] 实时缺 {len(getattr(self, '_last_push_rt_missing', []) or [])} 只，"
                           f"{delay_s}s 后补扫（不重复推送）")
            return True
        except Exception as e:
            self._emit_log(f"[策略推送] 补扫安排失败: {e}")
            return False

    def set_push_schedule(self, schedule: list, strategies: dict = None):
        """设置策略推送调度。
        schedule: [{strategy, hour, minute, enabled}, ...]
        strategies: {name: Strategy instance}
        """
        self._push_schedule = list(schedule) if schedule else []
        self._push_schedule_loaded = True
        if strategies:
            self._push_strategies = dict(strategies)

    def has_push_schedule(self) -> bool:
        """是否配置了启用的策略推送（未加载时从设置读取）。"""
        if not self._push_schedule_loaded:
            self._push_schedule = self._load_push_schedule_from_settings()
            self._push_schedule_loaded = True
        return any(s.get("enabled", True) for s in self._push_schedule)

    def set_strategies(self, strategies: dict):
        """注入策略注册表：{策略名: Strategy 实例}。

        推送/预筛选按策略名取实例，注册表为空时回退默认策略。
        """
        self._push_strategies = dict(strategies) if strategies else {}

    def _load_push_schedule_from_settings(self) -> list:
        """从 QSettings 读取 task/push_schedule，规范化并过滤失效策略。"""
        import json as _json
        raw = _settings_val("task/push_schedule", "")
        if not raw:
            return []
        try:
            entries = _json.loads(raw)
        except Exception:
            return []
        known = set(self._push_strategies)
        schedule = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            sname = str(entry.get("strategy", "") or "").strip()
            if not sname:
                continue
            if known and sname not in known:
                continue
            try:
                hour = int(entry.get("hour"))
                minute = int(entry.get("minute"))
            except (TypeError, ValueError):
                continue
            schedule.append({
                "strategy": sname,
                "hour": hour,
                "minute": minute,
                "enabled": bool(entry.get("enabled", True)),
            })
        return schedule

    def _register_strategy_pushes(self):
        """注册策略推送任务：按时间分组，同时间合并成一个 job。"""
        if not self._push_schedule:
            self._push_schedule = self._load_push_schedule_from_settings()
            self._push_schedule_loaded = True
        # 先清除旧推送任务
        for j in list(self._sched.get_jobs()):
            if j.id.startswith("push_"):
                j.remove()

        enabled = [s for s in self._push_schedule if s.get("enabled", True)]
        if not enabled:
            self._emit_log("[Scheduler] 未配置策略推送")
            return

        # 按时间分组
        groups = {}
        for s in enabled:
            key = (s["hour"], s["minute"])
            groups.setdefault(key, []).append(s["strategy"])

        for (hour, minute), strats in groups.items():
            job_id = f"push_{hour:02d}{minute:02d}"
            self._sched.add_job(
                lambda h=hour, m=minute: self._run_push_priority(
                    lambda: self._job_strategy_push(h, m)),
                CronTrigger(
                    day_of_week="mon-fri",
                    hour=hour,
                    minute=minute,
                    timezone=self.TIMEZONE,
                ),
                id=job_id,
                name=f"策略推送 {hour:02d}:{minute:02d}",
                replace_existing=True,
            )
            names = ", ".join(strats[:3])
            if len(strats) > 3:
                names += f" 等{len(strats)}个"
            self._emit_log(
                f"[Scheduler] 策略推送: {hour:02d}:{minute:02d} → {names}"
            )

    def _register_data_sync(self):
        """注册盘后数据下载任务。"""
        self._sched.add_job(
            lambda: self._run_task_gated("data_sync", "数据下载", "download", 3,
                                         self._data_sync_job),
            CronTrigger(
                day_of_week="mon-fri",
                hour=self._data_sync_hour,
                minute=self._data_sync_minute,
                timezone=self.TIMEZONE,
            ),
            id="data_sync",
            name="数据下载",
            replace_existing=True,
        )
        self._emit_log(
            f"[Scheduler] 数据下载: 每交易日 "
            f"{self._data_sync_hour:02d}:{self._data_sync_minute:02d}"
        )

    def _data_sync_job(self):
        """定时数据同步入口：执行数据同步，结束时回调 on_data_sync_done。"""
        if not try_acquire_download():
            self._emit_log("[数据同步] 已有下载在进行，本次定时同步跳过（完成后自动继续）")
            register_download_finished(self._on_data_sync_finished)
            return
        # 记录“本调用链持有下载会话”，供数据就绪闸门判断是否可重复下载
        self._dl_session_depth += 1
        try:
            self._job_data_sync()
        finally:
            self._dl_session_depth -= 1
            release_download()
            self._on_data_sync_finished()

    def _register_post_market(self):
        self._sched.add_job(
            lambda: self._run_task_gated("post_market", "盘后预筛选", "prefilter", 2,
                                         self._job_post_market, date_sensitive=True),
            CronTrigger(
                day_of_week="mon-fri",
                hour=self._post_market_hour,
                minute=self._post_market_minute,
                timezone=self.TIMEZONE,
            ),
            id="post_market_screen",
            name="盘后预筛选",
            replace_existing=True,
        )
        self._emit_log(
            f"[Scheduler] 盘后预筛选: 每交易日 "
            f"{self._post_market_hour:02d}:{self._post_market_minute:02d}"
        )

    

    def _register_holiday_check(self):
        """注册每日节假日校准任务（00:05，仅缺当年/次年官方数据时联网）。"""
        self._sched.add_job(
            self._job_holiday_check,
            CronTrigger(
                hour=0,
                minute=5,
                timezone=self.TIMEZONE,
            ),
            id="holiday_calibration",
            name="节假日校准",
            replace_existing=True,
        )
        self._emit_log("[Scheduler] 节假日校准: 每日 00:05（本地缺失才联网）")

    def _job_holiday_check(self):
        """每日节假日校准：TTL 内免联网，失败按原因分级提示（次日自动重试）。"""
        try:
            result = calibrate_holidays()
        except Exception as e:
            self._emit_log(f"[节假日校准] 异常: {e}")
            return
        years = result.get("years", {})
        ok = [y for y, st in years.items() if st == "ok"]
        status = holiday_status()
        info = status.get("years", {})
        last = status.get("last_check", {})
        if ok:
            for y in ok:
                cnt = info.get(y, {}).get("count", 0)
                srcs = "、".join(sorted(info.get(y, {}).get("sources") or {})) or "未知来源"
                self._emit_log(
                    f"[节假日校准] {y} 年官方节假日已更新（{cnt} 天休市，来源 {srcs}）")
        elif years and all(st == "skipped" for st in years.values()):
            self._emit_log("[节假日校准] 官方节假日已在复核期内（%d 天 TTL），无需联网"
                           % status.get("ttl_days", 7))
        else:
            # 未发布 / 不完整 / 源不可用分开说：三类都记成“数据源不可用”会误导排查
            for y, st in sorted(years.items()):
                if st == "ok":
                    continue
                reason = (last.get(y) or {}).get("reason") or "error"
                text = {"unpublished": "官方安排尚未发布，沿用预估日历，7 天后复核",
                        "incomplete": "数据不完整，本轮不采用（保留预估）",
                        "error": "数据源不可用，次日自动重试"}.get(reason, "未校准")
                self._emit_log(f"[节假日校准] {y} 年：{text}")

    def _data_sync_precheck(self, mode="quick"):
        """下载前完整性预检。返回决策 dict 或 None（未启用/异常）。

        mode="quick" 定时路径（保守）；mode="full" 手动路径。
        开关 task/data_sync/precheck（默认 1）控制是否启用。
        """
        try:
            if str(_settings_val("task/data_sync/precheck", "1")) != "1":
                return None
            target = datetime.now().strftime("%Y%m%d")
            ie = IntegrityEngine(self.data_dir,
                                 on_log=lambda m: self._emit_log(m))
            if mode == "full":
                cached = self._cached_full_report()
                if cached is not None:
                    self._emit_log("[数据同步] 复用上次完整性审查快照（本地数据未变化）")
                    return ie.decide_download(cached, target_date=target)
            rpt = ie.check(mode=mode)
            if mode == "full":
                self._save_full_audit(rpt)
            return ie.decide_download(rpt, target_date=target)
        except Exception as e:
            self._emit_log(f"[数据同步] 预检异常（走原流程）: {e}")
            return None

    def _cached_full_report(self):
        """读取健康台账中的 full 审查快照（指纹未变时）。"""
        try:
            from engine.data_health import cached_audit_report
            return cached_audit_report(self.data_dir, require_full=True)
        except Exception:
            return None

    def _save_full_audit(self, rpt):
        """把 full 审查结果写入健康台账。"""
        try:
            from engine.data_health import save_audit
            save_audit(self.data_dir, rpt, mode="full")
        except Exception:
            pass

    def _job_data_sync(self):
        """盘后数据同步：补全 .day + 复权因子 + 停牌记录"""
        now = datetime.now()
        if not is_trade_day(now):
            self._emit_log("[数据同步] 非交易日，跳过")
            return

        self._emit_log("[数据同步] ===== 开始数据同步 =====")
        self._update_status("data_sync", "running")

        try:
            if self.downloader is None:
                self._emit_log("[数据同步] 下载引擎未初始化，跳过")
                self._update_status("data_sync", "failed", error="引擎未初始化")
                self._ensure_minute_download()
                return

            # 下载前完整性预检（quick，保守）：skip → 直接完成；repair/full → 记录，本次仍走增量
            dec = self._data_sync_precheck("quick")
            if dec:
                if dec["action"] == "skip":
                    self._emit_log("[数据同步] 预检：数据已完整，本次跳过下载")
                    self._update_status("data_sync", "success", 0)
                    self._ensure_minute_download()
                    self._reconcile_data_gap(now.strftime("%Y%m%d"))
                    return
                if dec["action"] in ("repair", "full", "range"):
                    need = dec.get("repair_plan", {}).get("total_stocks", 0)
                    reasons = "，".join(dec.get("reasons", []))[:100]
                    self._emit_log(
                        "[数据同步] 预检：需修复 %d 项（%s），"
                        "本次仍走增量，建议手动执行修复" % (need, reasons))

            dl_result = self.downloader.download_incremental()

            # retry failed stocks
            fail_codes = dl_result.get("fail_codes", [])
            if fail_codes:
                retry = self.downloader.retry_failed(fail_codes, now.strftime("%Y%m%d"))
                dl_result["downloaded"] = dl_result.get("downloaded", 0) + retry.get("retry_ok", 0)
                dl_result["failed"] = _retry_failure_total(retry)
                if retry.get("retry_ok", 0) > 0:
                    self._emit_log("[数据同步] 重试恢复 %d 只" % retry["retry_ok"])

            # precache xdxr adjust factors
            self._emit_log("[数据同步] 缓存复权因子...")
            xdxr = self.downloader.precache_adjust_factors(dl_result.get("ok_codes", None))

            # 补全上证指数日线（贪恐指数大盘保护用）
            self._emit_log("[数据同步] 补全上证指数日线...")
            self.downloader.download_index()
            # 三期：额外指数（沪深300 / 中证1000）——贪恐 V2 的 RiskAppetite 因子用。
            # 【特殊备注：贪恐V2 三期】测试替身可能没有该方法，缺失即跳过（等价旧行为）。
            _extra = getattr(self.downloader, "download_extra_indices", None)
            if callable(_extra):
                _r = _extra() or {}
                _new = sum(int((v or {}).get("new_records", 0) or 0) for v in _r.values())
                self._emit_log(f"[数据同步] 额外指数日线: {len(_r)} 只, 新增 {_new}")

            # record unfillable suspension gaps
            behind_stocks = self.downloader._local_behind_stocks(now.strftime("%Y%m%d"))
            if behind_stocks:
                self.downloader._record_suspension_gaps(behind_stocks, now.strftime("%Y%m%d"))

            result = self.downloader.validate(now.strftime("%Y%m%d"))

            if dl_result.get("write_errors"):
                msg = f"磁盘空间不足/写入失败（{dl_result['write_errors']} 次）"
                self._emit_log(f"[数据同步] 警告: {msg}，部分数据可能未保存")
                self._update_status("data_sync", "failed", error=msg)
                self._register_data_gap(REASON_DOWNLOAD_FAILED, now.strftime("%Y%m%d"))
                return

            if not dl_result.get("error"):
                xd = xdxr.get("downloaded", 0) if xdxr else 0
                self._emit_log(
                    "[数据同步] 完成: 新增 %d, 跳过 %d, 失败 %d, 最新 %s, 复权因子 %d" % (
                        dl_result.get("downloaded", 0), dl_result.get("skipped", 0),
                        dl_result.get("failed", 0), result.get("latest", "?"), xd
                    )
                )
                self._update_status("data_sync", "success", result.get("total", 0))
                self._ensure_minute_download()
                self._run_post_download_audit()
                self._reconcile_data_gap(now.strftime("%Y%m%d"),
                                         result.get("latest", ""))
                if self.task_enabled.get("post_market", True):
                    self._auto_trigger_post_market("数据同步完成")
            else:
                self._emit_log("[数据同步] 下载失败")
                self._update_status("data_sync", "failed", error="下载失败")
                self._register_data_gap(REASON_DOWNLOAD_FAILED, now.strftime("%Y%m%d"))

        except Exception as e:
            self._emit_log("[数据同步] 异常: %s" % e)
            self._update_status("data_sync", "failed", error=str(e))
            self._register_data_gap(REASON_DOWNLOAD_FAILED, now.strftime("%Y%m%d"))

    def _run_post_download_audit(self):
        """下载后全量审查 + 去重 + 更新健康台账。"""
        try:
            from engine.data_health import run_post_download_audit
            depth = int(_settings_val("task/minute_download/depth", "22") or 22)
            try:
                repair_depth = int(_settings_val("task/minute_download/repair_depth", "60") or 60)
            except Exception:
                repair_depth = 60
            self._emit_log("[数据审查] 下载完成，开始完整性审查与去重...")
            out = run_post_download_audit(
                self.data_dir, on_log=lambda m: self._emit_log(m),
                minute_depth_days=depth, minute_repair_depth=repair_depth,
                minute_periods=minute_periods_setting())
            dedupe = out["dedupe"]
            rpt = out["report"]
            if dedupe.get("rewritten") or dedupe.get("duplicates_removed"):
                self._emit_log(
                    "[数据审查] 去重: 扫描 %d，重写 %d，清除重复 %d，错误 %d"
                    % (dedupe.get("scanned", 0), dedupe.get("rewritten", 0),
                       dedupe.get("duplicates_removed", 0), dedupe.get("errors", 0)))
            self._emit_log("[数据审查] 完成: %s" % rpt.summary().replace("\n", " | "))
        except Exception as e:
            self._emit_log(f"[数据审查] 异常: {e}")

    def _auto_trigger_post_market(self, reason: str, target_date: str = ""):
        """数据同步/下载完成后的自动盘后预筛选入口。

        与 15:35 定时任务、托盘/按钮手动触发共用任务注册表判定：
        同名「盘后预筛选」已在跑 → 跳过，避免并发重复跑全市场；
        当日已完成 → 跳过。

        target_date 显式指定数据日（缺口补偿补跑用）；为空时按当天判定。
        """
        if not self.task_enabled.get("post_market", True):
            return
        if any(t.get("name") == "盘后预筛选" for t in self._registry.active()):
            self._emit_log(f"[Scheduler] {reason}，盘后预筛选已在运行，跳过自动触发")
            return
        effective = (str(target_date) if target_date
                     else datetime.now().strftime("%Y%m%d"))
        if self._post_market_ran_date == effective:
            self._emit_log(f"[Scheduler] {reason}，今日盘后预筛选已完成，跳过")
            return
        self._emit_log(f"[Scheduler] {reason}，自动触发盘后预筛选...")
        if target_date:
            self._job_post_market(manual_trigger=True, target_date=target_date)
        else:
            self._job_post_market(manual_trigger=True)


    # ═══════════════ 数据缺口自愈（第 2 批，见 docs/plan-data-selfheal.md §5） ═══════════════

    def data_gap_enabled(self) -> bool:
        """自动补偿开关（默认开启；配置面板控件在第 3 批接入）。"""
        val = _settings_val("task/data_gap/enabled", True)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() not in ("0", "false", "no", "off")

    def notify_data_gap(self, reason: str = REASON_MANUAL, target: str = ""):
        """外部报告数据缺口（启动自检/手动维护/休眠恢复）。

        先按统一口径确认真落后再登记——休眠唤醒、启动自检都是无条件调用这里，
        不能每醒一次就白跑一次全量审查。
        """
        now = datetime.now()
        target = target or self.push_data_target(now)
        if not has_gap(self._market_state(target).get("latest", ""), target):
            self._settle_data_gap_ready(target)
            # 日线已达标：分钟线今日若没补齐，顺带排一次补偿
            self._mark_minute_selfheal_pending(target)
            return
        self._register_data_gap(reason, target)

    def _register_data_gap(self, reason: str, target: str = None):
        """登记缺口并按退避安排一次探测；无缺口时零开销（不做常驻轮询）。"""
        gap = getattr(self, "_data_gap", None)
        if gap is None or not self.data_gap_enabled():
            return
        now = datetime.now()
        target = target or self.push_data_target(now)
        if should_skip_probe(gap.data_ok_date, target):
            return
        first = not gap.gap
        gap.open(reason, now)
        if not can_probe(gap.probe_count):
            if first:
                self._emit_log(f"[数据自愈] {gap.describe()}，探测次数已用尽，等次日正常链路")
            return
        if daily_success_used(gap.last_success_date, target):
            return
        run_at = self._schedule_data_gap_probe()
        if first and run_at is not None:
            self._emit_log(f"[数据自愈] {gap.describe()}，已安排补偿探测 {run_at:%m-%d %H:%M}")

    def _schedule_data_gap_probe(self, run_at: datetime = None):
        """安排一次缺口探测；窗口外由 next_probe_at 顺延到开窗点。"""
        sched = getattr(self, "_sched", None)
        if sched is None:
            return None
        if run_at is None:
            run_at = next_probe_at(datetime.now(), self._data_gap.probe_count)
        try:
            sched.add_job(
                self._job_data_gap_probe, "date", run_date=run_at,
                id=self._data_gap_job_id, name="数据缺口补偿",
                replace_existing=True,
                # grace=None：休眠/挂起跨越探测点也照跑（探测自身会判窗口与额度），
                # 与 cron 任务“迟到超 300s 丢弃”不同——缺口探测重跑是幂等且便宜的。
                misfire_grace_time=None)
        except Exception as e:
            self._emit_log(f"[数据自愈] 安排探测失败: {e}")
            return None
        return run_at

    def _cancel_data_gap_probe(self):
        sched = getattr(self, "_sched", None)
        if sched is None:
            return
        try:
            sched.remove_job(self._data_gap_job_id)
        except Exception:
            pass

    def _job_data_gap_probe(self):
        """缺口补偿入口（APScheduler date job）：走注册表门控 + 资源忙顺延。"""
        self._run_task_gated("data_gap", "数据缺口补偿", "download", 3,
                             self._data_gap_probe)

    def _data_gap_probe(self):
        """一次缺口探测：日线增量 → 复权按需 → 指数 → 去重/全量审查 → 封存判定。"""
        gap = getattr(self, "_data_gap", None)
        if gap is None or not gap.gap:
            return
        now = datetime.now()
        target = self.push_data_target(now)
        if should_skip_probe(gap.data_ok_date, target):
            self._emit_log(f"[数据自愈] 目标日 {target} 当日已封存，跳过探测")
            self._cancel_data_gap_probe()
            return
        if not in_probe_window(now):
            run_at = next_probe_at(now, gap.probe_count)
            self._emit_log(f"[数据自愈] 不在可探测时间窗，顺延到 {run_at:%m-%d %H:%M}")
            self._schedule_data_gap_probe(run_at)
            return
        if getattr(self, "_push_priority", False):
            # 推送优先：补偿让路，短顺延且不耗探测额度
            run_at = now + timedelta(minutes=5)
            self._emit_log("[数据自愈] 推送优先窗口内，补偿顺延 5 分钟")
            self._schedule_data_gap_probe(run_at)
            return
        if daily_success_used(gap.last_success_date, target):
            self._emit_log("[数据自愈] 当日已成功补偿过一次，不再探测（等次日正常链路）")
            return
        if not can_probe(gap.probe_count):
            self._emit_log("[数据自愈] 探测次数已用尽，等次日正常链路")
            return

        gap.record_probe()
        self._emit_log(f"[数据自愈] 开始第 {gap.probe_count}/{MAX_PROBE_COUNT} 次探测"
                       f"（目标 {target}）")
        st = self._market_state(target)
        if st["ok"]:
            res = {"ok": True, "downloaded": 0, "reason": ""}
            self._emit_log(f"[数据自愈] 数据已就绪（最新 {st['latest']}），只做审查/封存判定")
        else:
            res = self._compensate_daily_level1(target)
            st = self._market_state(target)
        if not st["ok"]:
            self._emit_log(f"[数据自愈] 补偿未达标（最新 {st['latest'] or '无'}）: "
                           f"{res.get('reason') or '仍落后'}")
            self._reschedule_data_gap_probe()
            return

        gap.mark_success(target)
        # 日线达标 → 分钟线若今日未补齐，登记待补
        self._mark_minute_selfheal_pending(target)
        self._emit_log(f"[数据自愈] 数据已补到 {st['latest']}"
                       f"（新增 {res.get('downloaded', 0)}），开始去重/全量审查...")
        self._run_post_download_audit()
        reason = self._try_seal_data_gap(target, st["latest"])
        if reason == SEAL_PREFILTER_PENDING:
            # 当天预筛没跑成正是“补数据要救”的场景：用刚补好的数据补跑一次预筛
            self._auto_trigger_post_market(f"数据缺口补偿完成（目标 {target}）", target)
            reason = self._try_seal_data_gap(target, st["latest"])
        if reason != SEAL_OK:
            self._emit_log("[数据自愈] 当日不再重复探测；未完成的动作由下次正常链路接管")

    def _reschedule_data_gap_probe(self):
        gap = self._data_gap
        if not can_probe(gap.probe_count):
            self._emit_log(f"[数据自愈] 探测次数已用尽（{gap.probe_count}），等次日正常链路")
            return
        run_at = self._schedule_data_gap_probe()
        if run_at is not None:
            self._emit_log(f"[数据自愈] 退避 {backoff_minutes(gap.probe_count)} 分钟后重试"
                           f"（{run_at:%m-%d %H:%M}）")

    def _compensate_daily_level1(self, target: str) -> dict:
        """L1 补偿的下载段：日线增量 → 复权按需 → 指数（不含分钟线下载/补缺）。"""
        dl = self.downloader
        if dl is None:
            return {"ok": False, "downloaded": 0, "reason": "下载引擎未初始化"}
        if self._dl_session_depth > 0 or is_download_active():
            return {"ok": False, "downloaded": 0, "reason": "另有下载会话在进行"}
        if not try_acquire_download():
            return {"ok": False, "downloaded": 0, "reason": "未能获取下载会话"}
        downloaded = 0
        self._dl_session_depth += 1
        try:
            # 这一步同时充当连通性探测：拿不到目标日数据就退避，不用 ping 公网判网
            res = dl.smart_download("", target) or {}
            downloaded = int(res.get("downloaded", 0) or 0)
            self._emit_log(f"[数据自愈] 日线增量: 模式 {res.get('mode')}, "
                           f"新增 {downloaded}, 失败 {res.get('failed', 0)}")
            if res.get("error"):
                return {"ok": False, "downloaded": downloaded,
                        "reason": f"日线下载失败: {res['error']}"}
            ok_codes = res.get("ok_codes") or None
            if ok_codes:
                xd = dl.precache_adjust_factors(ok_codes) or {}
                self._emit_log(f"[数据自愈] 复权因子按需: 下载 {xd.get('downloaded', 0)}, "
                               f"跳过 {xd.get('skipped', 0)}, 失败 {xd.get('failed', 0)}")
            else:
                self._emit_log("[数据自愈] 复权因子: 本轮无新增日线，跳过")
            idx = dl.download_index() or {}
            self._emit_log(f"[数据自愈] 指数日线: 新增 {idx.get('new_records', 0)}, "
                           f"最新 {idx.get('latest', '?')}")
            # 三期：额外指数（沪深300 / 中证1000）；测试替身缺失即跳过
            # 【特殊备注：贪恐V2 三期】
            _extra = getattr(dl, "download_extra_indices", None)
            if callable(_extra):
                _r = _extra() or {}
                _new = sum(int((v or {}).get("new_records", 0) or 0) for v in _r.values())
                self._emit_log(f"[数据自愈] 额外指数日线: {len(_r)} 只, 新增 {_new}")
        except Exception as e:
            self._emit_log(f"[数据自愈] 补偿异常: {e}")
            return {"ok": False, "downloaded": downloaded, "reason": f"补偿异常: {e}"}
        finally:
            self._dl_session_depth -= 1
            release_download()
            self._invalidate_provider_cache()
        return {"ok": True, "downloaded": downloaded, "reason": ""}

    def _try_seal_data_gap(self, target: str, latest: str = "") -> str:
        """当日封存判定：数据达标 + 当日预筛完成 + 审查/去重快照干净。

        返回 SEAL_OK 或未通过原因（engine.data_gap 的 SEAL_* 常量）。
        """
        try:
            from engine.data_health import cached_health_snapshot
            snap = cached_health_snapshot(self.data_dir, require_full=True)
        except Exception as e:
            self._emit_log(f"[数据自愈] 读取审查快照失败: {e}")
            snap = None
        audit_ok = dedupe_ok = False
        if snap is not None:
            audit_ok = audit_clean(snap.get("report"))
            dedupe_ok = dedupe_clean(snap.get("dedupe"))
        reason = seal_state(
            target_date=target,
            local_latest=latest or self._market_state(target).get("latest", ""),
            post_market_ran_date=getattr(self, "_post_market_ran_date", ""),
            audit_ok=audit_ok, dedupe_ok=dedupe_ok,
            data_ok_date=self._data_gap.data_ok_date)
        if reason == SEAL_OK:
            self._data_gap.seal(target)
            self._cancel_data_gap_probe()
            self._emit_log(f"[数据自愈] 当日封存（目标 {target}）：数据达标、预筛完成、审查/去重干净")
            return SEAL_OK
        self._emit_log(f"[数据自愈] 未封存: {reason}")
        return reason

    def _settle_data_gap_ready(self, target: str, latest: str = "") -> bool:
        """数据被其它路径补齐后结算缺口：达标即清缺口，预筛已完成则顺带封存。"""
        gap = getattr(self, "_data_gap", None)
        if gap is None or not gap.gap:
            return False
        local = latest or self._market_state(target).get("latest", "")
        if has_gap(local, target):
            return False
        gap.clear()
        self._cancel_data_gap_probe()
        self._emit_log("[数据自愈] 数据已达标，缺口清除")
        # 日线达标：分钟线今日若没补齐，登记待补（分钟线以日线为交易基准）
        self._mark_minute_selfheal_pending(target)
        if getattr(self, "_post_market_ran_date", "") == target:
            self._try_seal_data_gap(target, local)
        return True

    def _reconcile_data_gap(self, target: str, latest: str = "") -> bool:
        """同步/下载结束后的缺口结算：仍落后→登记缺口；已达标→清缺口并尝试封存。"""
        local = latest or self._market_state(target).get("latest", "")
        if has_gap(local, target):
            self._register_data_gap(REASON_DOWNLOAD_FAILED, target)
            return False
        return self._settle_data_gap_ready(target, local)

    def _ensure_minute_download(self):
        """日线同步任一结束分支后，确保分钟线补齐；同交易日只跑一次。"""
        if not self.task_enabled.get("minute_download", False):
            return
        if not self.data_dir or not os.path.isdir(self.data_dir):
            return
        if self._push_priority:
            # 第 4 批：推送优先窗口内分钟线一律让路，推送结束后统一补跑
            self._minute_deferred = True
            self._emit_log("[分钟] 推送优先窗口内，分钟线补跑顺延到推送结束后")
            return
        today = datetime.now().strftime("%Y%m%d")
        if self._minute_ran_date == today:
            self._emit_log("[分钟] 今日分钟线同步已执行，跳过重复触发")
            return
        self._job_minute_download()

    def _job_minute_download(self, reason: str = "") -> bool:
        """日线数据下载完成后（可选）自动下载分钟线；开关默认关。

        运行收尾按结果记账（见 _note_minute_run_result）：仍有失败/未跑完 →
        登记「分钟线待补」并按退避安排自愈重试；补齐干净 → 清标记、取消补偿任务。
        """
        if not self.task_enabled.get("minute_download", False):
            return False
        if self._push_priority:
            # 第 4 批：推送优先期间不启动分钟线，等推送结束后补跑
            self._minute_deferred = True
            self._emit_log("[分钟] 推送优先窗口内，分钟线下载顺延到推送结束后")
            return False
        suffix = f"（{reason}）" if reason else ""
        self._emit_log(f"[Scheduler] 开始自动下载分钟线...{suffix}")
        self._update_status("minute_download", "running")
        self._minute_running = True
        self._minute_run_epoch += 1
        try:
            depth = int(_settings_val("task/minute_download/depth", "22") or 22)
            repair_depth = int(_settings_val(
                "task/minute_download/repair_depth", "60") or 60)
            from .minute_sync import (
                build_minute_repair_plan, plan_has_issues, format_plan_summary,
            )
            codes_by_period, summary = build_minute_repair_plan(
                self.data_dir, depth_days=depth, repair_depth=repair_depth,
                periods=minute_periods_setting(),
                on_log=self._emit_log, on_progress=self._on_minute_progress,
            )
            if not plan_has_issues(summary):
                from engine.minute_ledger import clear_minute_fallback
                if clear_minute_fallback(self.data_dir):
                    self._emit_log("[分钟] 分钟线已无缺口，自动清理失败备案")
                self._emit_log("[分钟] 本地分钟线已覆盖最近交易日，无需下载")
                self._update_status("minute_download", "success")
                self._minute_ran_date = datetime.now().strftime("%Y%m%d")
                self._note_minute_run_result(clean=True)
                return True

            self._emit_log("[分钟] 缺口规划: " + format_plan_summary(summary))
            if getattr(self, "minute_downloader", None) is None:
                from engine.minute_downloader import MinuteDownloader
                self.minute_downloader = MinuteDownloader(
                    self.data_dir, on_log=lambda m: self._emit_log(m),
                    on_progress=self._on_minute_progress)
            result = self.minute_downloader.repair_with_fallback(
                codes_by_period, depth_days=depth, repair_depth=repair_depth,
                periods=minute_periods_setting())
            for period, st in (result or {}).get("periods", {}).items():
                self._emit_log(
                    f"[分钟] {period}分修复: 成功 {st.get('ok', 0)} "
                    f"失败 {st.get('fail', 0)} 未变 {st.get('unchanged', 0)}"
                )
            self._update_status("minute_download", "success")
            self._minute_ran_date = datetime.now().strftime("%Y%m%d")
            self._note_minute_run_result(
                clean=not self._minute_run_has_issues(result))
            return True
        except Exception as e:
            self._emit_log(f"[Scheduler] 分钟线下载异常: {e}")
            self._update_status("minute_download", "failed", error=str(e))
            self._note_minute_run_result(clean=False)
            return False
        finally:
            self._minute_running = False
            if self._minute_abort_epoch >= self._minute_run_epoch > 0:
                # 本次运行期间收到“推送让路”中断：本次不算“今日已跑”，
                # 交 _resume_minute_after_push 补跑。epoch 只增不清，无清理竞态。
                self._minute_deferred = True
                self._minute_deferred_ui = False
                self._minute_ran_date = ""
                self._emit_log("[分钟] 分钟线被推送让路中断，推送结束后自动补跑")

    @staticmethod
    def _minute_run_has_issues(result) -> bool:
        """本次分钟线补缺是否仍有未完成项（失败/保底后仍失败/整体报错）。

        repair 段用 ok/fail/unchanged，全量保底下载段用 success/failed，
        两段都看 fail_codes 兜底（有失败代码即算没补齐）。
        """
        def _dirty(states) -> bool:
            for st in states:
                st = st or {}
                if int(st.get("fail", 0) or 0) > 0:
                    return True
                if int(st.get("failed", 0) or 0) > 0:
                    return True
                if st.get("fail_codes"):
                    return True
            return False

        data = result or {}
        if data.get("error"):
            return True
        if _dirty((data.get("periods") or {}).values()):
            return True
        return _dirty(((data.get("fallback") or {}).get("periods") or {}).values())

    # ═══════════ 分钟线自愈（第 4 批，见 docs/plan-data-selfheal.md §15） ═══════════

    def minute_selfheal_enabled(self) -> bool:
        """分钟线自愈开关：需同时开着「分钟线下载任务」与「数据自愈」。"""
        return (bool(self.task_enabled.get("minute_download", False))
                and self.data_gap_enabled())

    def _mark_minute_selfheal_pending(self, target: str = "") -> bool:
        """日线达标后登记「分钟线待补」并安排一次补偿（今日已补齐则不重复安排）。

        只在日线数据达标后调用：分钟线补缺以本地日线为交易基准，日线没落盘就补
        会漏掉最新交易日，等于白跑。
        """
        if not self.minute_selfheal_enabled():
            return False
        if getattr(self, "_minute_selfheal_pending", ""):
            return False
        if getattr(self, "_minute_ran_date", "") == datetime.now().strftime("%Y%m%d"):
            return False    # 今日已跑过且没有待补标记：不重复安排
        self._minute_selfheal_pending = target or self.push_data_target(datetime.now())
        run_at = self._schedule_minute_selfheal()
        if run_at is None:
            return False
        self._emit_log(f"[数据自愈] 分钟线今日未补齐，已安排补偿 "
                       f"{run_at:%m-%d %H:%M}（目标 {self._minute_selfheal_pending}）")
        return True

    def _note_minute_run_result(self, clean: bool, target: str = "") -> None:
        """分钟线一次运行收尾：补齐→清待补标记并取消补偿；仍有缺口→登记并重试。"""
        if clean:
            if getattr(self, "_minute_selfheal_pending", ""):
                self._emit_log("[数据自愈] 分钟线已补齐，取消待补重试")
            self._minute_selfheal_pending = ""
            self._minute_selfheal_attempts = 0
            self._cancel_minute_selfheal()
            return
        if not self.minute_selfheal_enabled():
            return
        if not target:
            target = self.push_data_target(datetime.now())
        self._minute_selfheal_pending = target or datetime.now().strftime("%Y%m%d")
        attempts = getattr(self, "_minute_selfheal_attempts", 0)
        if not can_probe(attempts, MAX_MINUTE_PROBE_COUNT):
            self._emit_log("[数据自愈] 分钟线仍未补齐，本次不再重试（等次日正常链路）")
            return
        run_at = self._schedule_minute_selfheal()
        if run_at is not None:
            self._emit_log(f"[数据自愈] 分钟线仍未补齐，"
                           f"{backoff_minutes(attempts)} 分钟后重试"
                           f"（{run_at:%m-%d %H:%M}）")

    def _schedule_minute_selfheal(self, run_at: datetime = None):
        """安排一次分钟线补偿；窗口外由 next_probe_at 顺延到开窗点。"""
        sched = getattr(self, "_sched", None)
        if sched is None:
            return None
        if run_at is None:
            run_at = next_probe_at(datetime.now(),
                                   getattr(self, "_minute_selfheal_attempts", 0))
        try:
            sched.add_job(
                self._job_minute_selfheal, "date", run_date=run_at,
                id=self._minute_selfheal_job_id, name="分钟线自愈",
                replace_existing=True, misfire_grace_time=None)
        except Exception as e:
            self._emit_log(f"[数据自愈] 安排分钟线补偿失败: {e}")
            return None
        return run_at

    def _cancel_minute_selfheal(self):
        sched = getattr(self, "_sched", None)
        if sched is None:
            return
        try:
            sched.remove_job(self._minute_selfheal_job_id)
        except Exception:
            pass

    def _job_minute_selfheal(self):
        """分钟线补偿入口（APScheduler date job）：走注册表门控 + 资源忙顺延。"""
        self._run_task_gated("minute_selfheal", "分钟线自愈", "minute_download", 3,
                             self._minute_selfheal_tick)

    def _minute_selfheal_tick(self):
        """一次分钟线补偿：窗口/让路/额度与日线缺口探测同一口径。"""
        if not getattr(self, "_minute_selfheal_pending", ""):
            self._cancel_minute_selfheal()
            return
        if not self.minute_selfheal_enabled():
            self._minute_selfheal_pending = ""
            self._cancel_minute_selfheal()
            self._emit_log("[数据自愈] 分钟线自愈开关已关闭，取消待补重试")
            return
        now = datetime.now()
        if getattr(self, "_push_priority", False):
            # 推送优先：让路且不耗额度
            self._schedule_minute_selfheal(now + timedelta(minutes=5))
            self._emit_log("[数据自愈] 推送优先窗口内，分钟线自愈顺延 5 分钟")
            return
        if not in_probe_window(now):
            run_at = next_probe_at(now, getattr(self, "_minute_selfheal_attempts", 0))
            self._emit_log(f"[数据自愈] 不在可探测时间窗，分钟线自愈顺延到 "
                           f"{run_at:%m-%d %H:%M}")
            self._schedule_minute_selfheal(run_at)
            return
        if not can_probe(getattr(self, "_minute_selfheal_attempts", 0),
                         MAX_MINUTE_PROBE_COUNT):
            self._minute_selfheal_pending = ""
            self._cancel_minute_selfheal()
            self._emit_log("[数据自愈] 分钟线自愈次数已用尽，等次日正常链路")
            return
        target = self._minute_selfheal_pending
        current = self.push_data_target(datetime.now())
        if current and target and current > target:
            # 目标交易日已前移（时间跨过 15:35）：先跟着前移，等当日日线落盘再补，
            # 否则会拿旧基准白跑一趟，还会用“今日已跑”挡住真正有效的那次补缺。
            self._minute_selfheal_pending = current
            target = current
            run_at = now + timedelta(minutes=15)
            self._emit_log(f"[数据自愈] 目标交易日已前移到 {current}，"
                           f"分钟线自愈顺延到 {run_at:%H:%M}")
            self._schedule_minute_selfheal(run_at)
            return
        state = self._market_state(target)
        if not state.get("ok"):
            # 分钟线以本地日线为交易基准：日线没达标就补会漏掉最新交易日
            run_at = now + timedelta(minutes=15)
            self._emit_log(f"[数据自愈] 日线尚未达标（最新 {state.get('latest') or '无'}），"
                           f"分钟线自愈顺延到 {run_at:%H:%M}")
            self._schedule_minute_selfheal(run_at)
            return
        self._minute_selfheal_attempts = getattr(self, "_minute_selfheal_attempts", 0) + 1
        self._emit_log(f"[数据自愈] 开始第 {self._minute_selfheal_attempts}/"
                       f"{MAX_MINUTE_PROBE_COUNT} 次分钟线补偿（目标 {target}）")
        self._job_minute_download(reason=f"分钟线自愈，目标 {target}")

    def _on_data_sync_finished(self):
        """统一的数据同步完成回调（含挂起等待时的延迟触发）。"""
        self._invalidate_provider_cache()
        self._refresh_stock_name_table()
        if hasattr(self, "on_data_sync_done") and self.on_data_sync_done:
            self.on_data_sync_done()

    def _invalidate_provider_cache(self):
        """下载写盘后清掉 provider 日期/列表缓存，避免读到旧值。"""
        p = getattr(self, "provider", None)
        if p is None:
            return
        for obj in (p, getattr(p, "_local", None)):
            if obj is not None and hasattr(obj, "invalidate_caches"):
                try:
                    obj.invalidate_caches()
                except Exception:
                    pass

    def _refresh_stock_name_table(self):
        """下载完成/扫描前刷新股票名称表（ST/摘帽判定依据）。

        联网引擎（Mootdx/PyTdx）在线拉取并写回
        TDX 本地缓存；纯本地 TDX 不可联网，名称表
        滞后时给出提示（可切联网引擎维护或通达信客户端下载）。
        """
        provider = getattr(self, "provider", None)
        if provider is None or not hasattr(provider, "refresh_stock_names"):
            return
        try:
            r = provider.refresh_stock_names()
        except Exception:
            return
        if not isinstance(r, dict):
            return
        reason = r.get("reason", "")
        if reason in ("up_to_date", "cooldown"):
            return
        if r.get("ok") and reason == "online":
            self._emit_log(f"[名称] 股票名称表已联网刷新 {r.get('count')} 只，ST/摘帽按最新名称判定")
            return
        stale = r.get("stale", False)
        if not stale:
            return
        if reason == "offline":
            # 纯本地引擎：本地名称表缺失/不全时用在线源补齐一次
            # （本入口跑在下载/后台线程，允许联网；失败按下方原提示处理）
            rescue = getattr(provider, "rescue_name_map_online", None)
            try:
                nm = rescue() or {} if callable(rescue) else {}
            except Exception:
                nm = {}
            if nm:
                self._emit_log(f"[名称] 股票名称表已联网补齐 {len(nm)} 只，ST/摘帽按最新名称判定")
                return
        days = r.get("days_behind")
        gap = f"（较本地行情滞后约 {days} 天）" if days else ""
        lack = "" if r.get("count_local", 1) else "（本地没有名称表）"
        if reason == "offline":
            self._emit_log("[名称] 本地名称表较旧" + gap + lack + "，ST/摘帽判定可能不准；"
                           "联网引擎(Mootdx/PyTdx)维护会自动更新，"
                           "或打开通达信客户端下载一次行情")
        elif reason == "online_unavailable":
            self._emit_log("[名称] 联网刷新名称表失败" + gap + "，稍后自动重试")

    def _job_post_market(self, manual_trigger=False, target_date: str = ""):
        """盘后预筛选：全市场 L1+L2 扫描 → 构建 A 日观察名单。

        target_date 显式指定目标数据日（数据缺口补偿补跑用）：跨零点或次日唤醒时
        若按“当天”算会把过期 P 日写成空档归档，也记错 _post_market_ran_date。
        """
        self._invalidate_provider_cache()
        now = datetime.now()
        today_str = now.strftime("%Y%m%d")

        if target_date:
            effective_str = str(target_date)
            self._emit_log(f"[盘后] 指定目标交易日: {effective_str}")
        # 手动触发 + 非交易日 → 使用最近交易日
        elif manual_trigger and not is_trade_day(now):
            effective = previous_trade_day(now)
            effective_str = effective.strftime("%Y%m%d")
            self._emit_log(f"[盘后] 非交易日，使用最近交易日: {effective_str}")
        else:
            effective_str = today_str

        # 防重复：今日已完成
        if self._post_market_ran_date == effective_str:
            self._emit_log("[盘后] 今日已完成预筛选，跳过")
            return

        if not manual_trigger and not is_trade_day(now):
            self._emit_log("[盘后] 非交易日，跳过")
            return

        # 数据新鲜度：落后/正在下载时必须先补齐再预筛选。
        # 【不要改回“不新鲜就直接跳过”】2026-09-11 的故障就是这条：本地数据停在
        # 上一交易日之前 → 预筛选直接 return → A 日观察名单整夜没更新 → 次日盘中
        # 推送全部 no_data（“A日观察名单数据不足”）。名单是次日推送的唯一输入，
        # 宁可盘后多花几分钟补齐，也不能跳过。
        # 只在“本次调用链已持有下载会话”（数据刚下过）时不重复下载：此时数据仍
        # 落后说明下载本身失败，立即重试无意义；15:35 的定时预筛选（未持锁）会再补一次。
        freshness = self.check_data_freshness()
        if freshness["syncing"] or not freshness["is_fresh"]:
            self._emit_log(
                f"[盘后] 数据未就绪（本地 {freshness['local_date'] or '无'}, "
                f"目标 {freshness['target_date'] or effective_str}, "
                f"缺 {freshness['missing']} 天），先补齐再预筛选...")
            ready = self.ensure_market_data_ready(effective_str)
            if not ready["ok"]:
                self._emit_log(f"[盘后] 数据补齐未完成: {ready['reason']}，本次跳过预筛选")
                self._update_status("post_market", "failed", error=ready["reason"])
                self._register_data_gap(REASON_STALE_ON_PREFILTER, effective_str)
                return
            self._emit_log(
                f"[盘后] 数据已补齐到 {ready['latest']}（新增 {ready['downloaded']}）")

        self._emit_log("[盘后] ===== 开始预筛选 =====")
        self._update_status("post_market", "running")

        try:
            latest = self.provider.get_latest_date()
            self._emit_log(f"[盘后] 最新数据: {latest}")

            # 读取预筛选策略列表
            pre_names = []
            try:
                raw = _settings_val("task/pre_screen_strategies", "")
                import json as _j4
                if raw:
                    pre_names = _j4.loads(raw)
            except Exception:
                pass

            strategies_to_screen = {}
            for sname in pre_names:
                if sname in self._push_strategies:
                    strategies_to_screen[sname] = self._push_strategies[sname]
            # 兜底并集：推送启用的策略必须都在盘后预筛集里。
            # 【不要删】若这里漏掉某个推送策略，次日盘中推送只能现场补建名单——那是
            # 全市场 L1 扫描（分钟级），盘中根本来不及；而 15:35 盘后补建一次几乎不
            # 增加成本。这里自动加入并告警，提醒把设置里的预筛策略补齐。
            for _sname in self._push_strategy_names():
                if _sname in strategies_to_screen:
                    continue
                _strat = self._push_strategies.get(_sname)
                if _strat is None:
                    continue
                strategies_to_screen[_sname] = _strat
                self._emit_log(
                    f"[盘后] 警告: 推送策略 {_sname} 不在盘后预筛集内，已自动加入"
                    f"（请在「设置→任务」补齐预筛策略）")
            if not strategies_to_screen and self.strategy:
                strategies_to_screen[self.strategy.name] = self.strategy

            total_signals = 0
            merged_signals = []
            for sname, strat in strategies_to_screen.items():
                self._emit_log(f"[盘后] 预筛选 {sname}...")
                signals = self.scanner.run(
                    target_date=latest,
                    strategy=strat,
                    prefixes=self._prefixes,
                    exclude_st=self._exclude_st,
                    exclude_xst=self._exclude_xst,
                    with_realtime=False,
                    check_bottom=False,
                    log_callback=self._emit_log,
                )
                self._emit_log(f"[盘后] {sname}: {len(signals)} 只入选")
                total_signals += len(signals)
                for sig in signals:
                    if not isinstance(sig.meta, dict):
                        sig.meta = {}
                    sig.meta["strategy"] = sname
                merged_signals.extend(signals)
                try:
                    self._build_a_watchlist(strat, sname, latest)
                except Exception as _a_err:
                    self._emit_log(f"[A日观察名单] {sname} 构建失败: {_a_err}")
                # 归档到 data_analysis/{策略}/{YYYY_MM_DD}/预筛.json
                from engine.history_archive import archive_daily
                _archive_root = os.path.dirname(self.data_dir)
                _stocks = [{"code": s.code, "name": s.name, "tag": s.tag,
                           "market": s.market, "pct_chg": s.pct_chg, "score": s.score,
                           "strategy": sname, "date": s.date}
                           for s in signals]
                archive_daily(_archive_root, sname, "预筛", _stocks, effective_str)

            # 推送策略若未包含在预筛列表中，也一并构建 A 日观察名单。
            # 【正常不该触发】上面已做“预筛集 ∪ 推送策略集”的并集，走不到这里；
            # 真触发了说明并集处也取不到策略实例（如策略注册表缺失），此处仅兜底
            # 补建名单、不补归档，且会打日志便于定位。
            for _sname in self._push_strategy_names():
                if _sname in strategies_to_screen:
                    continue
                _strat = self._push_strategies.get(_sname, self.strategy)
                if _strat is not None:
                    try:
                        self._build_a_watchlist(_strat, _sname, latest)
                    except Exception as _a_err:
                        self._emit_log(f"[A日观察名单] {_sname} 构建失败: {_a_err}")

            self._emit_log(f"[盘后] 合计: {total_signals} 只入选 ({len(strategies_to_screen)} 策略)")
            self._update_status("post_market", "success", total_signals)
            self._post_market_ran_date = effective_str
            if self.on_signals:
                self.on_signals("post_market", merged_signals)
            if self._archive_daily_push_enabled():
                try:
                    self._archive_daily_push_after_post_market(latest)
                except Exception as _arc_err:
                    self._emit_log(f"[每日推送] 盘后归档失败: {_arc_err}")

        except Exception as e:
            self._emit_log(f"[盘后] 异常: {e}")
            self._update_status("post_market", "failed", error=str(e))

    def _archive_daily_push_enabled(self) -> bool:
        raw = str(_settings_val("task/post_market/archive_daily_push", "1")).strip().lower()
        return raw not in ("0", "false", "no", "off", "")

    def _archive_daily_push_after_post_market(self, target_date: str):
        """盘后只归档每日推送：不发 PushPlus，不弹托盘。"""
        names = self._push_strategy_names()
        if not names:
            return
        candidate_state = {}
        for sname in names:
            strat = self._push_strategies.get(sname, self.strategy)
            if strat is None:
                continue
            try:
                candidates, state = self._ensure_a_watchlist(
                    strat, sname, target_date)
            except Exception as e:
                self._emit_log(f"[每日推送] {sname} 观察名单异常: {e}")
                candidates, state = [], "error"
            candidate_state[sname] = (candidates, state)
        if not candidate_state:
            return
        self._emit_log("[每日推送] 盘后归档（仅记录，不发送）")
        self._run_push_pipeline(
            list(candidate_state), target_date, candidate_state,
            with_realtime=False, notify=False, send=False,
            archive_date=target_date, title_label="盘后归档",
            push_type="盘后",
        )
        if self.on_signals:
            self.on_signals("daily_push_archive", [])

    def _job_strategy_push(self, hour: int, minute: int, notify: bool = True,
                           send: bool = True):
        """策略推送：按时间分组扫描 → 合并推送。
        同时刻多个策略合并为一条推送，内容标注各策略名称。
        """
        now = datetime.now()
        if not is_trade_day(now):
            self._emit_log("[策略推送] 非交易日，跳过")
            return

        hm = now.hour * 100 + now.minute
        if hm < 925 or hm > 1505:
            self._emit_log(f"[策略推送] 非交易时段 ({now:%H:%M})，跳过")
            return

        # 找到此时刻的策略列表
        strats = []
        for s in self._push_schedule:
            if s.get("enabled", True) and s["hour"] == hour and s["minute"] == minute:
                strats.append(s["strategy"])

        if not strats:
            return

        strat_names = ", ".join(strats)
        self._emit_log(f"[策略推送] {now:%H:%M} → {strat_names}")
        self._update_status("strategy_push", "running")

        # 数据新鲜度闸门：数据未到前一交易日时不发「0 只命中」误导消息
        try:
            expected = previous_trade_day(now).strftime("%Y%m%d")
            latest = self.provider.get_latest_date() if self.provider else ""
            if latest and latest < expected:
                reason = f"数据未就绪：本地 {latest}，应有 {expected}"
                self._emit_log(f"[策略推送] {reason}，本次不推送")
                self._update_status("strategy_push", "failed", error=reason)
                if not self._past_push_window():
                    self._defer_push_retry(hour, minute)
                return
        except Exception:
            pass

        # 贪恐 V2 当日值预热：与本次扫描并行算（推送时直接取缓存，不占推送时间）
        self._prewarm_emotion()

        # 第 4 批：确认本次真会推送后，再让分钟线让路（中断运行中的分钟线）；
        # 推送结束后由 _run_push_priority 的 finally 统一补跑。
        self.abort_minute_download()

        # 合并所有策略的 A 日观察名单；缺失/过期时现场补建
        candidate_state = {}
        all_candidates = set()
        for sname in strats:
            strat = self._push_strategies.get(sname, self.strategy)
            candidates, state = self._ensure_a_watchlist(strat, sname, now.strftime("%Y%m%d"))
            self._emit_log(f"[策略推送] {sname} A日观察名单: {len(candidates)} 只 ({state})")
            candidate_state[sname] = (candidates, state)
            all_candidates.update(candidates)

        candidates = list(all_candidates)
        rt = {}
        gate_note = ""
        data_note = ""
        rt_note = ""
        data_meta = {}
        if candidates:
            self._emit_log(f"[策略推送] 合并A日观察名单: {len(candidates)} 只")
            # 数据就绪闸门：只等/补观察名单（最小集合），不等全市场
            # （详见 docs/plan-push-data-readiness.md）
            gate = self.ensure_push_data_ready(candidates)
            if gate["state"] == "skipped":
                self._emit_log(f"[策略推送] 数据不就绪，本次不推: {gate['reason']}")
                self._update_status("strategy_push", "failed", error=gate["reason"])
                if not self._past_push_window():
                    self._defer_push_retry(hour, minute)
                return
            if gate["state"] == "degraded":
                # 覆盖够门槛但不完整：剔除未覆盖股票后再跑，并在正文/归档标注
                keep = set(gate["ready_codes"])
                for _n, (_cs, _st) in list(candidate_state.items()):
                    candidate_state[_n] = ([c for c in _cs if c in keep], _st)
                all_candidates = set()
                for _cs, _st in candidate_state.values():
                    all_candidates.update(_cs)
                candidates = list(all_candidates)
                gate_note = (f"⚠️ 数据状态：观察名单覆盖 {gate['covered']}/{gate['total']}"
                             f"（缺 {len(gate['not_ready'])} 只已剔除），"
                             f"基准日 {gate['target']}")
                data_meta = {"data_coverage": round(float(gate["coverage"]), 4),
                             "data_target": gate["target"],
                             "data_missing": len(gate["not_ready"])}
                self._emit_log(f"[策略推送] {gate_note}")
                self._emit_log(f"[策略推送] 就绪数据 {len(candidates)} 只待确认")
            elif gate["state"] == "ready":
                # 第 4 批：正文补一行数据状态，便于盘中核对“跑的是哪天的数据”
                data_note = (f"📊 数据状态：观察名单 {gate['total']} 只已就绪"
                             f"（基准日 {gate['target']}）")
                _waited = float(gate.get("waited") or 0.0)
                if _waited >= 0.5:
                    data_note += f"，等待 {_waited:.0f}s 补齐"
                self._emit_log(f"[策略推送] {data_note}")
            if not candidates:
                self._emit_log("[策略推送] 就绪数据为空，本次不推")
                self._update_status("strategy_push", "failed", error="就绪数据为空")
                return
            rt = self.provider.get_realtime_quotes(candidates, force=True)
            if not rt:
                # L3 实时确认拿不到行情会把全部信号判为“未确认”丢弃（scanner L3），
                # 照推等于误报“确无命中”，因此这里不推，改为延后补推。
                reason = _push_realtime_fail_reason(self.provider)
                self._emit_log(f"[策略推送] 实时行情不可用，本次不推: {reason}")
                self._update_status("strategy_push", "failed", error=reason)
                if not self._past_push_window():
                    self._defer_push_retry(hour, minute)
                return
            rt_note = _realtime_source_note(self.provider)
            if rt_note:
                self._emit_log(f"[策略推送] {rt_note}")
        else:
            self._emit_log("[策略推送] 所有A日观察名单为空")

        today = now.strftime("%Y%m%d")
        self._run_push_pipeline(
            strats, today, candidate_state,
            with_realtime=True, rt=rt, notify=notify,
            notes=[data_note, gate_note, rt_note],
            archive_date=today, data_meta=data_meta,
            send=send,
        )
        # 缺票补扫：有「实时缺失」代码且仍在窗口内 → 安排只重扫+重归档（不重复推送）
        missing = list(getattr(self, "_last_push_rt_missing", None) or [])
        if missing and not self._past_push_window():
            self._schedule_partial_retry(hour, minute)

    def _run_push_pipeline(self, strats, target_date, candidate_state, *,
                           with_realtime: bool, rt: dict = None,
                           notify: bool = True, notes: list = None,
                           archive_date: str = "", data_meta: dict = None,
                           title_label: str = "盘中推送",
                           push_type: str = "盘中", send: bool = True):
        """各策略扫描 → 合并结果 → 归档 → 推送（盘中实时 / 盘后重跑共用）。

        target_date: 扫描定位日（盘中=当天；盘后=本地最新数据日，即 P 日）。
        with_realtime: 盘中 True 走 L3 实时确认；盘后 False，仅 L2 最终选股。
        archive_date: 结果归档日（盘后写实际使用的最新数据日，供事后核对）。
        """
        rt = rt or {}
        data_meta = data_meta or {}
        archive_date = archive_date or target_date
        strat_names = ", ".join(strats)
        all_results = []
        rt_missing_codes = []  # 各策略「实时缺失、无法判定」的代码并集

        for sname in strats:
            strat = self._push_strategies.get(sname, self.strategy)
            own_candidates, state = candidate_state.get(sname, ([], "empty"))
            if not own_candidates:
                reason = {
                    "empty": "确无命中",
                    "error": "补跑失败",
                    "no_data": "A日观察名单数据不足",
                }.get(state, "确无命中")
                self._emit_log(f"[策略推送] {sname} 无候选，原因: {reason}")
                all_results.append({"strategy": sname, "empty": True, "reason": reason})
                continue
            signals = self.scanner.run(
                target_date=target_date,
                strategy=strat,
                prefixes=self._prefixes,
                exclude_st=self._exclude_st,
                exclude_xst=self._exclude_xst,
                with_realtime=with_realtime,
                log_callback=self._emit_log,
                codes=own_candidates,
                quiet=True,
            )
            missing_getter = getattr(self.scanner, "realtime_missing", None)
            if callable(missing_getter):
                rt_missing_codes.extend(missing_getter() or [])
            if not signals:
                all_results.append({"strategy": sname, "empty": True, "reason": "空"})
            for sig in signals:
                pct = sig.pct_chg
                if pct == 0:
                    try:
                        qi = rt.get(sig.code, {})
                        price = float(qi.get("price", 0) or 0)
                        prev = float(qi.get("prev_close", 0) or 0)
                        if prev > 0:
                            pct = (price - prev) / prev * 100
                    except Exception:
                        pass
                all_results.append({
                    "code": sig.code, "name": sig.name, "tag": sig.tag,
                    "market": sig.market, "pct_chg": round(pct, 2),
                    "strategy": sname, "score": getattr(sig, "score", None),
                    "push_type": push_type,
                })

        real_hits = [r for r in all_results if r.get("code")]
        hit_total = len(real_hits)
        empty_count = len(all_results) - hit_total
        missing = sorted(set(rt_missing_codes)) if with_realtime else []
        self._last_push_rt_missing = missing
        msg = f"[策略推送] {hit_total} 只命中（{len(strats)} 策略）"
        if empty_count:
            msg += f" | 无命中 {empty_count} 策略"
        if missing:
            if len(missing) <= RT_MISSING_INLINE_MAX:
                msg += f" | 实时缺 {len(missing)} 只：{','.join(missing)}"
            else:
                msg += f" | 实时缺 {len(missing)} 只"
        self._emit_log(msg)
        # 归档到 data_analysis/{策略}/{YYYY_MM_DD}/推送.json（当天多次合并去重，含空结果占位）
        if all_results:
            from engine.history_archive import merge_push_dedup
            _aroot = os.path.dirname(self.data_dir)
            _by_sname = {}
            for _r in all_results:
                _by_sname.setdefault(_r["strategy"], []).append(_r)
            for _sname, _recs in _by_sname.items():
                _dated = [{**_r, "date": archive_date, **data_meta} for _r in _recs]
                merge_push_dedup(_aroot, _sname, _dated, archive_date)
        self._update_status("strategy_push", "success", hit_total)

        # 推送（含空结果占位，确保每个策略都出现在推送内容里）
        if all_results and send and self.pusher and self.pusher.has_tokens():
            push_time = datetime.now().strftime("%H:%M")
            title = f"{strat_names} · {title_label} {push_time}"
            # 分阶段计时（贪恐行 / 发送）：贪恐行走带时限缓存，发送含配图；
            # 用时明细写 logs/push.log，慢推送可事后精确到秒。
            _t_fg = time.monotonic()
            fg_line = self._build_fg_push_line()
            _fg_s = time.monotonic() - _t_fg
            for _line in list(notes or []) + [self._minute_let_way_note()]:
                if _line:
                    fg_line = f"{fg_line}\n{_line}" if fg_line else _line
            _t_send = time.monotonic()
            ok = self.pusher.send(title, all_results, push_time, fg_line=fg_line)
            _send_s = time.monotonic() - _t_send
            self._emit_log(f"[策略推送] 推送完成: {ok} 个渠道, {hit_total} 只")
            self._log_push_timing(title, _fg_s, _send_s, ok, hit_total)
        elif all_results and send:
            self._emit_log("[策略推送] 未配置推送渠道，跳过推送")

        # 只向 UI 回传真实命中，托盘计数不被空占位污染
        if notify and real_hits and self.on_signals:
            self.on_signals("strategy_push", real_hits)

    # ═══════════════ 手动触发 ═══════════════

    def trigger_download(self):
        """触发数据下载（扫描发现本地数据缺失时自动下载）。完成后回调 on_data_sync_done。"""
        self._emit_log("[Scheduler] 触发数据下载...")
        self.run_data_sync_now()

    def run_data_sync_now(self):
        """手动立即执行数据下载。无本地数据时全量下载，否则增量。结束时回调 on_data_sync_done。"""
        self._run_task_gated("data_sync", "数据下载", "download", 3,
                             self._run_data_sync_now_impl)

    def _run_data_sync_now_impl(self):
        """手动数据下载实现体（被 run_data_sync_now 登记后执行）。"""
        self._emit_log("[Scheduler] 手动触发数据下载...")
        if not try_acquire_download():
            self._emit_log("[数据下载] 已有下载在进行，本次跳过（完成后自动继续）")
            register_download_finished(self._on_data_sync_finished)
            return
        self._dl_session_depth += 1
        try:
            # 手动路径：full 预检 → skip 直接完成；repair 先修复再增量
            if self.downloader is not None:
                dec = self._data_sync_precheck("full")
                if dec:
                    if dec["action"] == "skip":
                        self._emit_log("[数据下载] 预检：数据已完整，无需下载")
                        self._update_status("data_sync", "success", 0)
                        self._ensure_minute_download()
                        return
                    if dec["action"] == "range":
                        latest = self.provider.get_latest_date() if self.provider else ""
                        if latest:
                            self._emit_log(
                                "[数据下载] 预检：发现短文件，先补缺失历史区间...")
                            try:
                                self.downloader.complete_range("20200101", latest)
                            except Exception as e:
                                self._emit_log(f"[数据下载] 区间修复异常: {e}")
                    if dec["action"] == "repair":
                        plan = dec.get("repair_plan", {})
                        need = plan.get("total_stocks", 0)
                        self._emit_log(
                            "[数据下载] 预检：发现 %d 项需修复，先修复再增量..." % need)
                        try:
                            ie = IntegrityEngine(
                                self.data_dir,
                                on_log=lambda m: self._emit_log(m))
                            ok = ie.repair(plan, self.downloader, recheck=False)
                            self._emit_log(
                                "[数据下载] 修复" + ("完成" if ok else "有失败项") + "，继续增量下载")
                        except Exception as e:
                            self._emit_log(f"[数据下载] 修复异常（继续增量）: {e}")
            if self.downloader is not None:
                info = self.downloader.scan_local()
                if info["total"] == 0:
                    self._emit_log("[数据下载] 无本地数据，启动全量下载...")
                    self._update_status("data_sync", "running")
                    dl = self.downloader.download_full("20180101", info["target"])
                    if not dl.get("error"):
                        self._emit_log("[数据下载] 全量下载完成")
                        self._update_status("data_sync", "success", 0)
                        # 自动触发分钟线下载（可选）
                        self._ensure_minute_download()
                        self._run_post_download_audit()
                        self._reconcile_data_gap(info["target"])
                        # 自动触发盘后预筛选
                        if self.task_enabled.get("post_market", True):
                            self._auto_trigger_post_market("全量下载完成")
                    else:
                        self._emit_log(f"[数据下载] 全量下载失败: {dl.get('error')}")
                        self._update_status("data_sync", "failed", error="下载失败")
                        self._register_data_gap(REASON_DOWNLOAD_FAILED, info["target"])
                    return
            self._job_data_sync()
        finally:
            self._dl_session_depth -= 1
            release_download()
            self._on_data_sync_finished()

    def run_post_market_now(self, force=False):
        """手动立即执行盘后预筛选。"""
        if force:
            self._post_market_ran_date = ""
        self._emit_log("[Scheduler] 手动触发盘后预筛选...")
        self._run_task_gated("post_market", "盘后预筛选", "prefilter", 2,
                             lambda: self._job_post_market(manual_trigger=True),
                             date_sensitive=True)

    def _warn_local_coverage(self, log_callback=None):
        """联网引擎本地日线不足时，扫描会退化为在线逐股拉取，先给一条显式提示。

        只读检查、不改扫描行为；纯本地 TDX 没有 _local 时直接跳过。
        """
        local = getattr(self.provider, "_local", None)
        if local is None:
            return
        try:
            count = len(local.get_stock_list(self._prefixes) or [])
        except Exception:
            return
        min_codes = getattr(type(self.provider), "_UNIVERSE_MIN_CODES", 3000)
        if count >= min_codes:
            return
        msg = (f"[分析] 本地日线仅 {count} 只（<{min_codes}），本次将退化为在线逐股扫描、"
               "速度会明显变慢；建议先到「数据」页执行一键维护/全量下载后再扫描")
        if log_callback:
            log_callback(msg)
    def run_screen_for_date(self, strategy, date_str: str, log_callback=None,
                            strategy_hash: str = "",
                            cancel_event=None, data_latest: str = "",
                            archive_root: str = "") -> int:
        """按指定策略扫描指定日期并落归档（分析面板「扫描该日」用）。

        筛选口径：全市场 L1+L2、含 P 日确认（首次止跌，或停顿重启后再次止跌的
        第二次止跌也算——P-1 创本轮新低，P 日不创新低且收阳，今收>今开）、
        不实时确认；非交易日不扫描、不写归档；本地数据不足时结果可能偏少。
        数据覆盖门禁：本地 K 线最新日未达到目标日时不扫描、不落档（提示先维护，
        避免把“数据空档”写成已归档，导致最近交易日之后永远补不上）。
        返回入选数量。
        """
        sname = getattr(strategy, "name", "")
        if not sname or not date_str:
            return 0
        def _log(msg):
            if log_callback:
                log_callback(msg)
        try:
            target_dt = datetime.strptime(date_str, "%Y%m%d")
            if not is_trade_day(target_dt):
                _log(f"[分析] {date_str} 非交易日，无需扫描")
                return 0
        except ValueError:
            _log(f"[分析] 日期格式非法: {date_str}")
            return 0
        try:
            if cancel_event is not None and cancel_event.is_set():
                _log(f"[分析] 已取消 {sname} ({date_str}) 扫描")
                return 0
            if not data_latest:
                try:
                    getter = getattr(self.provider, "get_latest_date", None)
                    if getter is not None:
                        data_latest = str(getter() or "").strip()
                except Exception:
                    data_latest = ""
            if data_latest and data_latest < date_str:
                _log(f"[分析] {date_str} 本地数据仅到 {data_latest}，数据不足，本次跳过"
                     "（请先完成数据维护再扫描，避免生成空档归档）")
                return 0
            self._warn_local_coverage(_log)
            _log(f"[分析] 筛选 {sname} ({date_str})...")
            signals = self.scanner.run(
                target_date=date_str,
                strategy=strategy,
                prefixes=self._prefixes,
                exclude_st=self._exclude_st,
                exclude_xst=self._exclude_xst,
                with_realtime=False,
                check_bottom=True,
                log_callback=_log,
                cancel_event=cancel_event,
            )
            _log(f"[分析] {sname}: {len(signals)} 只入选")
            for sig in signals:
                if not isinstance(sig.meta, dict):
                    sig.meta = {}
                sig.meta["strategy"] = sname
            # archive_root：重扫用的临时归档根（先落 staging、校验通过才替换正式归档）
            root = archive_root or os.path.dirname(self.data_dir)
            stocks = [{"code": s.code, "name": s.name, "tag": s.tag,
                       "market": s.market, "pct_chg": s.pct_chg, "score": s.score,
                       "strategy": sname, "date": s.date}
                      for s in signals]
            if strategy_hash:
                from engine.history_archive import archive_analysis_daily
                archive_analysis_daily(root, sname, stocks, date_str, strategy_hash,
                                       data_date=data_latest)
            else:
                from engine.history_archive import archive_daily
                archive_daily(root, sname, "分析", stocks, date_str)
            return len(signals)
        except Exception as e:
            _log(f"[分析] 异常: {e}")
            return 0

    def run_screen_for_month(self, strategy, year: int, month: int,
                            log_callback=None, progress_callback=None,
                            cancel_event=None, strategy_hash: str = "",
                            force_overwrite: bool = False,
                            overwrite_dates=None, archive_root: str = "") -> dict:
        """批量扫描某年某月全部交易日并落「分析」归档（分析面板「扫描本月」用）。

        规则：跳过非交易日、跳过今天之后；已有分析归档时默认跳过（补缺），
        force_overwrite=True 时覆盖全部已归档日期并写入最新策略指纹；
        overwrite_dates 传入的日期即使已归档也会被覆盖重扫（用于仅重扫
        策略指纹不一致的日期，其余一致归档保留）。
        可中途取消（cancel_event 在日与日之间检查）。
        返回 {"scanned": 扫描天数, "skipped": 跳过已有分析, "future": 未来跳过,
              "nontrade": 非交易日, "total": 入选总数, "total_days": 当月交易日数,
              "nodata": 本地数据未覆盖跳过, "stale": 空档归档重扫数,
              "days": {日期: 入选数}}。
        """
        import calendar as _cal
        sname = getattr(strategy, "name", "")
        stats = {"scanned": 0, "skipped": 0, "future": 0, "nontrade": 0,
                 "total": 0, "total_days": 0, "days": {},
                 "nodata": 0, "stale": 0}
        if not sname:
            return stats
        def _log(msg):
            if log_callback:
                log_callback(msg)
        try:
            ndays = _cal.monthrange(year, month)[1]
        except ValueError:
            _log(f"[扫描本月] 非法月份: {year}-{month}")
            return stats
        today = datetime.now()
        trade_days = []
        for day in range(1, ndays + 1):
            d = datetime(year, month, day)
            if d.date() > today.date():
                stats["future"] += 1
                continue
            if not is_trade_day(d):
                stats["nontrade"] += 1
                continue
            trade_days.append(d)
        stats["total_days"] = len(trade_days)
        if not trade_days:
            _log(f"[扫描本月] {year}-{month} 无交易日可扫描")
            return stats
        from engine.history_archive import (list_dates_with_analysis_records,
                                            load_analysis_meta,
                                            analysis_records_count)
        root = os.path.dirname(self.data_dir)
        archived = set(list_dates_with_analysis_records(root, sname))
        overwrite_dates = set(overwrite_dates or ())
        if is_download_active():
            _kind = ""
            try:
                _kind = str(get_active_download_kind() or "")
            except Exception:
                _kind = ""
            # 分钟线下载只写 minline，不碰月扫描读取的日线：不应阻塞本月扫描。
            # 日线下载/维护/修复（kind 默认 download）仍要跳过，避免半份日线扫出空档归档。
            if _kind != "minute":
                _log("[扫描本月] 本地数据正在下载/维护中，本次跳过（完成后请重新扫描，避免空档归档）")
                return stats
            _log("[扫描本月] 分钟线下载进行中，日线数据不受影响，继续按现有本地日线扫描")
        data_latest = ""
        try:
            getter = getattr(self.provider, "get_latest_date", None)
            if getter is not None:
                data_latest = str(getter() or "").strip()
        except Exception:
            data_latest = ""
        if data_latest:
            _log(f"[扫描本月] 本地数据最新 {data_latest}")
        _log(f"[扫描本月] {year}-{month} 交易日 {len(trade_days)} 天，开始补缺扫描...")
        self._warn_local_coverage(_log)

        def _archive_is_stale(ds: str) -> bool:
            """归档写入时本地数据未覆盖该日（空档）→ 数据到位后应重扫覆盖。"""
            meta = load_analysis_meta(root, sname, ds) or {}
            dd = meta.get("data_date") or ""
            if dd and dd < ds:
                return True
            if not dd and analysis_records_count(root, sname, ds) == 0:
                return True  # 旧格式 0 条记录，视为数据空档而非真实“无入选”
            return False

        for idx, d in enumerate(trade_days, 1):
            if cancel_event is not None and cancel_event.is_set():
                _log("[扫描本月] 用户取消")
                break
            ds = d.strftime("%Y%m%d")
            if progress_callback:
                progress_callback(idx, len(trade_days), ds)
            if data_latest and data_latest < ds:
                stats["nodata"] += 1
                _log(f"[扫描本月] {ds} 本地数据仅到 {data_latest}，数据不足，"
                     "跳过（先完成数据维护再重扫，避免空档归档）")
                continue
            if ds in archived and not force_overwrite and ds not in overwrite_dates:
                if not _archive_is_stale(ds):
                    stats["skipped"] += 1
                    continue
                stats["stale"] += 1
                _log(f"[扫描本月] {ds} 存在空档归档（写入时数据未覆盖该日），"
                     "数据已到位，重扫覆盖")
            _kw = {"archive_root": archive_root} if archive_root else {}
            n = self.run_screen_for_date(strategy, ds, log_callback=_log,
                                         strategy_hash=strategy_hash,
                                         cancel_event=cancel_event,
                                         data_latest=data_latest, **_kw)
            stats["scanned"] += 1
            stats["total"] += n
            stats["days"][ds] = n
        _extra = []
        if stats["nodata"]:
            _extra.append(f"数据不足跳过 {stats['nodata']}")
        if stats["stale"]:
            _extra.append(f"空档归档重扫 {stats['stale']}")
        _tail = (" / " + " / ".join(_extra)) if _extra else ""
        _log(f"[扫描本月] 完成: 扫描 {stats['scanned']} 天 / 入选 {stats['total']} 只 / "
             f"跳过已有分析 {stats['skipped']} / 非交易日 {stats['nontrade']} / "
             f"未来 {stats['future']}{_tail}")
        return stats

    def run_screen_for_year(self, strategy, year: int, log_callback=None,
                            progress_callback=None, cancel_event=None,
                            strategy_hash: str = "") -> dict:
        """年度补缺：逐月调用 run_screen_for_month(补缺)，已有归档的交易日跳过。"""
        stats = {"scanned": 0, "skipped": 0, "future": 0, "nontrade": 0,
                 "total": 0, "total_days": 0, "days": {}, "nodata": 0,
                 "stale": 0, "months": 0}
        if not getattr(strategy, "name", ""):
            return stats

        def _log(msg):
            if log_callback:
                log_callback(msg)

        _log(f"[扫描年度] {year} 年：逐月补缺（已归档的交易日跳过）...")
        for month in range(1, 13):
            if cancel_event is not None and cancel_event.is_set():
                _log("[扫描年度] 用户取消")
                break
            m = self.run_screen_for_month(
                strategy, year, month, log_callback=log_callback,
                progress_callback=progress_callback, cancel_event=cancel_event,
                strategy_hash=strategy_hash, force_overwrite=False)
            for k in ("scanned", "skipped", "future", "nontrade", "total",
                      "total_days", "nodata", "stale"):
                stats[k] += int(m.get(k) or 0)
            stats["days"].update(m.get("days") or {})
            stats["months"] += 1
        _log(f"[扫描年度] 完成: 扫描 {stats['scanned']} 天 / 入选 {stats['total']} 只 / "
             f"跳过已归档 {stats['skipped']} / 数据不足 {stats['nodata']}")
        return stats

    def run_push_now(self, strategies: list = None, notify: bool = True):
        """Manual trigger: run push for given strategies (default: all enabled)."""
        if not self._push_schedule:
            self._push_schedule = self._load_push_schedule_from_settings()
            self._push_schedule_loaded = True
        now = datetime.now()
        if strategies is None:
            strategies = [s["strategy"] for s in self._push_schedule if s.get("enabled", True)]
        if not strategies:
            self._emit_log("[Scheduler] no enabled push strategies")
            return
        self._emit_log(f"[Scheduler] manual push: {', '.join(strategies)}")
        saved = list(self._push_schedule)
        self._push_schedule = [{"strategy": s, "hour": now.hour, "minute": now.minute, "enabled": True} for s in strategies]
        try:
            self._run_push_priority(
                lambda: self._job_strategy_push(now.hour, now.minute, notify=notify))
        finally:
            self._push_schedule = saved

    def run_intraday_now(self, strategies: list = None):
        """手动立即执行盘中扫描与推送（默认所有启用的推送策略）。

        委托 run_push_now 复用唯一的多策略盘中推送实现。
        """
        self.run_push_now(strategies)

    def rerun_push_now(self, strategies: list = None) -> bool:
        """托盘「重跑推送」：交易日 15:35 后按最新数据重跑并推送。

        盘中（09:25~15:05）不做任何事（返回 False）——盘中走「立即推送」的实时
        重跑；“原样重发最近归档”同样是「立即推送」的语义。这里只负责盘后：用本地
        最新交易日数据、无实时重跑最终选股（check_bottom=True）后推送。
        """
        now = datetime.now()
        hm = now.hour * 100 + now.minute
        if not (is_trade_day(now) and hm >= 1535):
            self._emit_log(
                f"[策略推送] 重跑推送：当前非盘后时段 ({now:%H:%M})，已忽略")
            return False
        self._emit_log("[策略推送] 重跑推送（盘后，按最新数据重跑）")
        self.run_push_after_hours(strategies, notify=True)
        return True

    def run_push_after_hours(self, strategies: list = None, notify: bool = True):
        """盘后重跑推送：用本地最新交易日数据重跑最终选股（无实时）后推送。

        与盘中推送的唯一差别是 with_realtime=False、target_date 取本地最新数据日，
        并以该日作为 P 日复用当天的 A 日观察名单（缺失/过期时现场重建）。数据未补齐
        到最新交易日时不推，避免把旧数据当成最新结果发出去。
        """
        if not self._push_schedule_loaded:
            self._push_schedule = self._load_push_schedule_from_settings()
            self._push_schedule_loaded = True
        if strategies is None:
            strategies = [s["strategy"] for s in self._push_schedule
                          if s.get("enabled", True)]
        if not strategies:
            self._emit_log("[Scheduler] no enabled push strategies")
            return

        target = self.push_data_target()      # 盘后 >=15:30 → 当天
        ready = self.ensure_market_data_ready(target)
        if not ready["ok"]:
            reason = ready.get("reason") or f"本地数据未补齐到 {target}"
            self._emit_log(f"[策略推送] 盘后重跑：数据未就绪（{reason}），本次不推")
            self._update_status("strategy_push", "failed", error=reason)
            return
        latest = self.provider.get_latest_date() or target
        self._emit_log(f"[策略推送] 盘后重跑数据基准日: {latest}")

        self._update_status("strategy_push", "running")
        self.abort_minute_download()

        def _job():
            candidate_state = {}
            for sname in strategies:
                strat = self._push_strategies.get(sname, self.strategy)
                candidates, state = self._ensure_a_watchlist(strat, sname, latest)
                self._emit_log(
                    f"[策略推送] {sname} A日观察名单: {len(candidates)} 只 ({state})")
                candidate_state[sname] = (candidates, state)
            data_note = f"📊 数据状态：基准日 {latest}（盘后重跑，无实时确认）"
            self._run_push_pipeline(
                strategies, latest, candidate_state,
                with_realtime=False, notify=notify, notes=[data_note],
                archive_date=latest, title_label="盘后推送",
                push_type="盘后",
            )

        self._run_push_priority(_job)

    def run_push_manual(self, strategies: list = None):
        """托盘手动推送：交易时段重跑当前结果，非交易时段重发最后一次归档。"""
        if not self._push_schedule_loaded:
            self._push_schedule = self._load_push_schedule_from_settings()
            self._push_schedule_loaded = True
        if strategies is None:
            strategies = [s["strategy"] for s in self._push_schedule
                          if s.get("enabled", True)]
        if not strategies:
            self._emit_log("[Scheduler] no enabled push strategies")
            return

        now = datetime.now()
        hm = now.hour * 100 + now.minute
        if is_trade_day(now) and 925 <= hm <= 1505:
            self._emit_log(f"[Scheduler] manual push live: {', '.join(strategies)}")
            self.run_push_now(strategies, notify=False)
            return

        self._emit_log(f"[Scheduler] manual push resend last: {', '.join(strategies)}")
        self._resend_last_push(strategies, now)

    def _resend_last_push(self, strategies: list, now: datetime):
        """非交易时段：把各策略最近一次推送归档原样重发给所有 PushPlus 渠道。"""
        if not self.pusher or not self.pusher.has_tokens():
            self._emit_log("[策略推送] 未配置推送渠道，跳过推送")
            return

        from engine.history_archive import load_latest_push_records

        base_dir = os.path.dirname(self.data_dir) if self.data_dir else ""
        results = []
        for sname in strategies:
            latest_records = []
            if base_dir:
                _, latest_records = load_latest_push_records(base_dir, sname)
            if latest_records:
                for record in latest_records:
                    record = dict(record)
                    record.setdefault("strategy", sname)
                    results.append(record)
            else:
                results.append({"strategy": sname, "empty": True,
                                "reason": "无历史推送记录"})

        if not results:
            return
        title = f"{', '.join(strategies)} · 盘中推送 {now:%H:%M}"
        fg_line = self._build_fg_push_line()
        ok = self.pusher.send(title, results, now.strftime("%H:%M"), fg_line=fg_line)
        self._emit_log(f"[策略推送] 重发完成: {ok} 个渠道")

    # ═══════════════ 内部工具 ═══════════════

    def _on_minute_progress(self, cur: int, total: int):
        """分钟线下载按 10% 步进输出百分比进度条。"""
        if cur < 0:
            self._minute_progress_pct = -1
            self._emit_log("[分钟] 正在连接数据源...")
            return
        if total <= 0:
            return
        pct = max(0, min(100, int(cur * 100 / total)))
        last = getattr(self, "_minute_progress_pct", -1)
        if pct >= last + 10 or pct == 100:
            self._minute_progress_pct = pct
            bar = "[" + "#" * (pct // 5) + "-" * (20 - pct // 5) + "]"
            self._emit_log(f"[分钟] {bar} {pct}% ({cur}/{total})")

    def _on_download_progress(self, cur: int, total: int):
        """按 10% 步进输出百分比进度条，避免逐条刷屏。"""
        if cur < 0:
            self._dl_progress_pct = -1
            self._emit_log("[下载] 正在连接数据源...")
            return
        if total <= 0:
            return
        pct = max(0, min(100, int(cur * 100 / total)))
        last = getattr(self, "_dl_progress_pct", -1)
        if pct >= last + 10 or pct == 100:
            self._dl_progress_pct = pct
            bar = "[" + "#" * (pct // 5) + "-" * (20 - pct // 5) + "]"
            self._emit_log(f"[下载] {bar} {pct}% ({cur}/{total})")

    def _emit_log(self, msg: str):
        if self.on_log:
            self.on_log(msg)

    def _update_status(self, task: str, status: str, count: int = 0, error: str = None):
        result = "OK" if status == "success" else ("FAIL" if status == "failed" else "")
        self.task_status[task] = {
            "last_run": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "status": status,
            "count": count,
            "error": error,
        }
        if self.on_status:
            self.on_status(task, self.task_status[task])

    def _watchlist_path(self, strategy_name: str) -> str:
        """策略 A 日观察名单路径。"""
        root = os.path.dirname(self.data_dir)
        wl_dir = os.path.join(root, "strategies", strategy_name)
        return os.path.normpath(os.path.join(wl_dir, "watchlist.json"))

    def _load_a_watchlist(self, strategy_name: str):
        """读取 A 日观察名单，返回 (meta, stocks)。旧格式返回 (None, [])。"""
        import json as _json
        try:
            with open(self._watchlist_path(strategy_name), "r", encoding="utf-8") as f:
                data = _json.load(f)
        except Exception:
            return None, []
        if data.get("mode") != "a_watch":
            return None, []
        stocks = [s for s in data.get("stocks", []) if s.get("code")]
        return data, stocks

    def _strategy_fingerprint(self, strategy, strategy_name: str) -> str:
        """当前策略的规范化指纹（源码+参数），用于判断观察名单是否需重建。"""
        try:
            from engine.strategy_manager import strategy_fingerprint as _fp
            root = os.path.join(os.path.dirname(self.data_dir), "strategies")
            return _fp(strategy_name,
                       params=getattr(strategy, "params", None),
                       strategies_root=root)
        except Exception:
            return ""

    def _save_a_watchlist(self, strategy_name: str, data_date: str, stocks: list,
                          strategy_hash: str = ""):
        """把 A 日观察名单原子写入策略目录 watchlist.json。"""
        import json as _json
        root = os.path.dirname(self.data_dir)
        wl_dir = os.path.join(root, "strategies", strategy_name)
        os.makedirs(wl_dir, exist_ok=True)
        payload = {
            "mode": "a_watch",
            "version": 1,
            "data_date": data_date,
            "strategy_hash": strategy_hash,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "stocks": stocks,
        }
        with open(self._watchlist_path(strategy_name), "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False, indent=2)

    def _build_a_watchlist(self, strategy, strategy_name: str, data_date: str) -> list:
        """构建 A 日观察名单：全市场 L1 → 逐只补记 A 日明细 → 写盘。"""
        from config import DEFAULT_MAX_BARS_PREFILTER, DEFAULT_STOCK_READ_TIMEOUT_S
        from deadline import call_with_deadline
        self._emit_log(f"[A日观察名单] {strategy_name} 构建 {data_date}...")
        items = self.scanner.prefilter_codes(
            strategy,
            prefixes=self._prefixes,
            exclude_st=self._exclude_st,
            exclude_xst=self._exclude_xst,
            log_callback=self._emit_log)
        name_map = self.provider.get_stock_name_map()
        stocks = []
        for code, _fpath in items:
            try:
                df = call_with_deadline(
                    self.provider.get_kline, DEFAULT_STOCK_READ_TIMEOUT_S,
                    code, DEFAULT_MAX_BARS_PREFILTER,
                    adjust=self.scanner._adj_mode, default=None)
            except Exception:
                df = None
            if df is None or len(df) == 0:
                continue
            try:
                a_dates = [str(d) for d in strategy.a_days(df, code)]
            except Exception:
                a_dates = []
            stocks.append({
                "code": code,
                "name": name_map.get(code, code),
                "a_dates": a_dates,
                "a_date": a_dates[0] if a_dates else "",
            })
        self._save_a_watchlist(strategy_name, data_date, stocks,
                               self._strategy_fingerprint(strategy, strategy_name))
        self._emit_log(f"[A日观察名单] {strategy_name}: {len(stocks)} 只写入 watchlist.json")
        return stocks

    def _ensure_a_watchlist(self, strategy, strategy_name: str, today: str):
        """确保 A 日观察名单为当前本地数据日期生成。

        返回 (codes, state)。state: ok/rebuilt/empty/error/no_data。
        """
        latest = self.provider.get_latest_date()
        if not latest:
            self._emit_log(f"[A日观察名单] {strategy_name} 本地数据不可用")
            return [], "no_data"
        try:
            prev = previous_trade_day(datetime.strptime(today, "%Y%m%d"))
            expected = prev.strftime("%Y%m%d")
        except Exception:
            expected = today
        if latest < expected:
            self._emit_log(
                f"[A日观察名单] {strategy_name} 本地数据 {latest} 不足 {expected}，无法补建")
            return [], "no_data"
        meta, stocks = self._load_a_watchlist(strategy_name)
        current_hash = self._strategy_fingerprint(strategy, strategy_name)
        if (meta and meta.get("data_date") == latest
                and (not meta.get("strategy_hash")
                     or meta.get("strategy_hash") == current_hash)):
            codes = self._active_watchlist_codes(strategy, stocks, today)
            return codes, "ok"
        # 【盘中不要现场重建】名单与当前最新数据日/策略指纹不一致时需要重建，
        # 而重建 = 全市场 L1 扫描（分钟级），盘中会把推送拖超时；此时先复用现有
        # 名单（L2 与推送就绪闸门会兜底校验覆盖度），并提示盘后重建。
        now = datetime.now()
        in_session = (is_trade_day(now)
                      and 925 <= now.hour * 100 + now.minute <= 1505)
        if in_session and stocks:
            self._emit_log(
                f"[A日观察名单] {strategy_name} 名单数据日 "
                f"{meta.get('data_date') or '未知'} 与本地最新 {latest} 不一致，"
                f"盘中不现场重建（全市场 L1 太慢），先复用现有名单，盘后重跑预筛选")
            return self._active_watchlist_codes(strategy, stocks, today), "ok"
        try:
            built = self._build_a_watchlist(strategy, strategy_name, latest)
        except Exception as e:
            self._emit_log(f"[A日观察名单] {strategy_name} 补建失败: {e}")
            return [], "error"
        codes = self._active_watchlist_codes(strategy, built, today)
        if not codes:
            return [], "empty"
        return codes, "rebuilt"

    def _active_watchlist_codes(self, strategy, stocks, today):
        """按 A 日距离窗口过滤观察名单；无 A 日明细的股票保留（由 L2 兜底）。"""
        active_dates = self._active_a_dates(strategy, today)
        codes = []
        for stock in stocks:
            code = stock.get("code") if isinstance(stock, dict) else stock
            if not code:
                continue
            a_dates = stock.get("a_dates") if isinstance(stock, dict) else []
            if not a_dates or not active_dates:
                codes.append(code)
                continue
            if any(str(d).replace("-", "")[:8] in active_dates for d in a_dates):
                codes.append(code)
        return codes

    def _active_a_dates(self, strategy, today):
        """返回当日 P 日对应的有效 A 日集合（YYYYMMDD）。"""
        getter = getattr(strategy, "a_day_window", None)
        if not callable(getter):
            return set()
        try:
            window = getter()
        except Exception:
            return set()
        if not window:
            return set()
        dist_min, dist_max = window
        try:
            today_dt = datetime.strptime(today, "%Y%m%d")
        except Exception:
            return set()
        active = set()
        for dist in range(int(dist_min), int(dist_max)):
            cur = today_dt
            for _ in range(dist):
                cur = previous_trade_day(cur)
            active.add(cur.strftime("%Y%m%d"))
        return active

    def _push_strategy_names(self):
        """启用推送任务中的策略名列表（去重前原样返回）。"""
        if not self._push_schedule_loaded:
            self._push_schedule = self._load_push_schedule_from_settings()
            self._push_schedule_loaded = True
        return [s.get("strategy") for s in self._push_schedule
                if s.get("enabled", True) and s.get("strategy")]

    def _rebuild_watchlist_for_push(self, strategy, sname: str, today: str):
        """旧版兼容：候选池为空时补跑上一交易日盘后预筛选（已不再用于推送）。

        返回 (candidate_codes, ran)。ran=True 表示确实执行过了预筛选，
        即便结果为空也能区分“确无命中”和“补跑失败”。
        """
        try:
            prev = previous_trade_day(datetime.strptime(today, "%Y%m%d"))
            prev_str = prev.strftime("%Y%m%d")
        except Exception:
            prev_str = today
        self._emit_log(f"[策略推送] {sname} A日观察名单为空，补跑 {prev_str} 盘后预筛选...")
        try:
            latest = self.provider.get_latest_date()
            if latest and latest < prev_str:
                self._emit_log(
                    f"[策略推送] 本地数据最新为 {latest}，不足 {prev_str}，无法补跑"
                )
                return [], False
            signals = self.scanner.run(
                target_date=prev_str,
                strategy=strategy,
                prefixes=self._prefixes,
                exclude_st=self._exclude_st,
                exclude_xst=self._exclude_xst,
                with_realtime=False,
                check_bottom=False,
                log_callback=self._emit_log,
            )
        except Exception as e:
            self._emit_log(f"[策略推送] {sname} A日观察名单补跑失败: {e}")
            return [], False

        self._save_watchlist(signals, sname)
        try:
            from engine.history_archive import archive_daily
            _aroot = os.path.dirname(self.data_dir)
            _stocks = [{"code": sig.code, "name": sig.name, "tag": sig.tag,
                        "market": sig.market, "pct_chg": sig.pct_chg,
                        "score": sig.score, "strategy": sname, "date": sig.date}
                       for sig in signals]
            archive_daily(_aroot, sname, "预筛", _stocks, prev_str)
        except Exception as e:
            self._emit_log(f"[策略推送] 补跑归档失败: {e}")
        candidates = [sig.code for sig in signals]
        self._emit_log(f"[策略推送] {sname} 补跑完成: {len(candidates)} 只候选")
        return candidates, True

    def get_watchlist(self, strategy_name: str = "") -> list:
        """读取策略 A 日观察名单股票代码列表（strategies/{策略名}/watchlist.json）。"""
        import json as _json
        root = os.path.dirname(self.data_dir)
        if strategy_name:
            wl_dir = os.path.join(root, "strategies", strategy_name)
        else:
            wl_dir = self.data_dir
        wl_path = os.path.normpath(os.path.join(wl_dir, "watchlist.json"))
        candidates = []
        for base in [wl_path]:
            try:
                base = os.path.normpath(base)
                if os.path.exists(base):
                    with open(base, "r", encoding="utf-8") as f:
                        wl = _json.load(f)
                    candidates = [
                        s.get("code", "") for s in wl.get("stocks", [])
                        if s.get("code")
                    ]
                    if candidates:
                        return candidates
            except Exception:
                pass
        return candidates


    def _save_watchlist(self, signals, strategy_name: str = ""):
        """Save pre-screening results to strategy-specific watchlist."""
        import json as _json
        if not strategy_name:
            return  # 必须有策略名，不允许污染 market_data/watchlist.json
        root = os.path.dirname(self.data_dir)
        wl_dir = os.path.join(root, "strategies", strategy_name)
        os.makedirs(wl_dir, exist_ok=True)
        wl_path = os.path.normpath(os.path.join(wl_dir, "watchlist.json"))
        try:
            stocks = []
            for sig in signals:
                stocks.append({
                    "code": sig.code,
                    "name": sig.name,
                    "tag": sig.tag,
                    "score": sig.score,
                    "pct_chg": sig.pct_chg,
                    "market": sig.market,
                })
            with open(wl_path, "w", encoding="utf-8") as f:
                _json.dump({"stocks": stocks, "date": self.provider.get_latest_date()}, f, ensure_ascii=False, indent=2)
            self._emit_log(f"[盘后] 已保存 {len(stocks)} 只到A日观察名单: {wl_path}")
        except Exception as e:
            self._emit_log(f"[盘后] 保存A日观察名单失败: {e}")

    # 兼容 timedelta import for _job_data_sync
    from datetime import timedelta as _td
