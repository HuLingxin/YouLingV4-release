# -*- coding: utf-8 -*-
"""数据缺口补偿的纯逻辑：缺口判定 / 探测时间窗 / 退避 / 当日封存。

设计见 docs/plan-data-selfheal.md §5、§11（第 1 批，零行为变更）：
- 本模块只做判定，不联网、不读写文件、不改全局状态，便于单测；
  真正的补偿调度在第 2、3 批接入 engine/scheduler.py。
- 日期口径：目标日一律由调用方用 domain.calendar.needed_data_date() 算好后传入；
  “当日封存”与“审查/去重快照”都按同一个**目标数据日**比对，跨零点不误判，
  也与 _post_market_ran_date（存的是目标数据日）保持一致。
"""
from dataclasses import dataclass
from datetime import datetime, timedelta


# 缺口来源（方案 §5.1 gap_reason）
REASON_DOWNLOAD_FAILED = "download_failed"
REASON_MISSED_SCHEDULE = "missed_schedule"
REASON_STALE_ON_PREFILTER = "stale_on_prefilter"
REASON_MANUAL = "manual"
GAP_REASONS = (REASON_DOWNLOAD_FAILED, REASON_MISSED_SCHEDULE,
               REASON_STALE_ON_PREFILTER, REASON_MANUAL)

# 探测节奏（方案 §5.4）
FIRST_PROBE_DELAY_MINUTES = 12      # 发现缺口后 10~15 分钟，避开下载源 300s 冷却
PROBE_BACKOFF_MINUTES = (30, 60, 120, 240)
MAX_PROBE_COUNT = 8
# 分钟线补偿额度：分钟线单次补缺耗时长（全市场读盘 + 下载），额度比日线小得多，
# 失败留给次日正常链路，避免整夜反复重扫
MAX_MINUTE_PROBE_COUNT = 3
WINDOW_START_HHMM = 1535            # 交易日 15:35 开窗
WINDOW_END_HHMM = 830               # 次日 08:30 关窗（盘中 08:31~15:34 不探测）

# 封存判定结果（日志/单测断言用）
SEAL_OK = "sealed"
SEAL_NO_TARGET = "no_target"
SEAL_DATA_BEHIND = "data_behind"
SEAL_PREFILTER_PENDING = "prefilter_pending"
SEAL_AUDIT_NOT_CLEAN = "audit_not_clean"
SEAL_DEDUPE_NOT_CLEAN = "dedupe_not_clean"

_ISSUE_BLOCKING = ("gap", "corrupt", "missing", "market_missing")


def normalize_date(value) -> str:
    """把日期规整成 YYYYMMDD；空/非法返回空串。"""
    s = str(value or "").strip()
    if len(s) == 8 and s.isdigit():
        return s
    return ""


def has_gap(local_latest, target_date) -> bool:
    """本地最新数据日 < 目标日即存在缺口。

    本地日期缺失/非法视为有缺口（一点数据都没有）；目标日未知时不制造缺口。
    """
    target = normalize_date(target_date)
    if not target:
        return False
    latest = normalize_date(local_latest)
    if not latest:
        return True
    return latest < target


def in_probe_window(now: datetime, is_trade_day_fn=None) -> bool:
    """是否处于可探测时间窗：交易日 15:35 ~ 次日 08:30，非交易日全天。

    is_trade_day_fn 仅用于单测注入；默认走 domain.calendar.is_trade_day。
    """
    if not _is_trade_day(now, is_trade_day_fn):
        return True
    hhmm = now.hour * 100 + now.minute
    return hhmm >= WINDOW_START_HHMM or hhmm <= WINDOW_END_HHMM


def backoff_minutes(probe_count: int) -> int:
    """已探测次数 → 下次探测等待分钟数（缺口清除后调用方需归零）。"""
    try:
        count = int(probe_count)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        return FIRST_PROBE_DELAY_MINUTES
    idx = min(count, len(PROBE_BACKOFF_MINUTES)) - 1
    return PROBE_BACKOFF_MINUTES[idx]


def next_probe_at(now: datetime, probe_count: int, is_trade_day_fn=None) -> datetime:
    """按退避算出下次探测时刻；落窗口外则顺延到当天开窗点。"""
    candidate = now + timedelta(minutes=backoff_minutes(probe_count))
    if in_probe_window(candidate, is_trade_day_fn):
        return candidate
    hhmm = candidate.hour * 100 + candidate.minute
    if WINDOW_END_HHMM < hhmm < WINDOW_START_HHMM:
        return candidate.replace(hour=WINDOW_START_HHMM // 100,
                                  minute=WINDOW_START_HHMM % 100,
                                  second=0, microsecond=0)
    return candidate


def can_probe(probe_count: int, max_probe_count: int = MAX_PROBE_COUNT) -> bool:
    """本次缺口是否还允许探测（达到上限后交给次日正常链路）。"""
    try:
        count = int(probe_count)
        limit = int(max_probe_count)
    except (TypeError, ValueError):
        return False
    return 0 <= count < limit


def daily_success_used(last_success_date, target_date) -> bool:
    """同一目标数据日最多成功补偿一次。"""
    last = normalize_date(last_success_date)
    return bool(last) and last == normalize_date(target_date)


def audit_clean(report) -> bool:
    """审查快照无断档/损坏/缺失/全市场缺失日才算干净（None = 无快照）。"""
    kinds = _issue_kinds(report)
    if kinds is None:
        return False
    return not any(k in _ISSUE_BLOCKING for k in kinds)


def dedupe_clean(dedupe) -> bool:
    """去重快照 0 重复、0 错误才算干净。"""
    if not isinstance(dedupe, dict):
        return False
    try:
        return (int(dedupe.get("duplicates_removed", -1)) == 0
                and int(dedupe.get("errors", -1)) == 0)
    except (TypeError, ValueError):
        return False


def should_skip_probe(data_ok_date, target_date) -> bool:
    """当日封存命中（该目标数据日已达标并完成动作）时不再自动探测。"""
    target = normalize_date(target_date)
    return bool(target) and normalize_date(data_ok_date) == target


def seal_state(*, target_date, local_latest, post_market_ran_date,
               audit_ok, dedupe_ok, data_ok_date="") -> str:
    """封存判定：数据达标 + 当日盘后预筛成功 + 审查/去重快照干净。

    返回 SEAL_OK 或第一个未满足的原因。注：审查只卡日线的断档/损坏/缺失，
    不卡分钟线抽样——L1 补偿链不含分钟线下载，卡分钟线会导致永远无法封存。
    """
    target = normalize_date(target_date)
    if not target:
        return SEAL_NO_TARGET
    if normalize_date(data_ok_date) == target:
        return SEAL_OK
    if has_gap(local_latest, target):
        return SEAL_DATA_BEHIND
    if normalize_date(post_market_ran_date) != target:
        return SEAL_PREFILTER_PENDING
    if not audit_ok:
        return SEAL_AUDIT_NOT_CLEAN
    if not dedupe_ok:
        return SEAL_DEDUPE_NOT_CLEAN
    return SEAL_OK


@dataclass
class GapState:
    """缺口状态（方案 §5.1）；纯数据容器，落盘/日志由调用方决定。"""

    gap: bool = False
    gap_since: str = ""
    gap_reason: str = ""
    probe_count: int = 0
    last_success_date: str = ""
    data_ok_date: str = ""

    def open(self, reason: str, now: datetime = None):
        """置位缺口；已在缺口中不覆盖首次发现时间，但原因可更新。"""
        if not self.gap:
            self.gap = True
            self.gap_since = _stamp(now)
            self.probe_count = 0
        self.gap_reason = reason if reason in GAP_REASONS else REASON_MANUAL
        return self

    def record_probe(self):
        self.probe_count = int(self.probe_count) + 1
        return self

    def mark_success(self, target_date):
        self.last_success_date = normalize_date(target_date)
        return self

    def seal(self, target_date):
        """封存：缺口清零、探测计数归零、记录已达标的目标数据日。"""
        self.gap = False
        self.gap_since = ""
        self.gap_reason = ""
        self.probe_count = 0
        self.data_ok_date = normalize_date(target_date)
        return self

    def clear(self):
        self.gap = False
        self.gap_since = ""
        self.gap_reason = ""
        self.probe_count = 0
        return self

    def sealed_for(self, target_date) -> bool:
        return should_skip_probe(self.data_ok_date, target_date)

    def describe(self) -> str:
        if self.gap:
            return ("数据缺口: reason=%s since=%s 已探测=%d/%d"
                    % (self.gap_reason or REASON_MANUAL, self.gap_since or "-",
                       int(self.probe_count), MAX_PROBE_COUNT))
        if self.data_ok_date:
            return "数据已封存: target=%s" % self.data_ok_date
        return "数据无缺口"

    def to_dict(self) -> dict:
        return {
            "gap": bool(self.gap),
            "gap_since": self.gap_since,
            "gap_reason": self.gap_reason,
            "probe_count": int(self.probe_count),
            "last_success_date": self.last_success_date,
            "data_ok_date": self.data_ok_date,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            return cls()
        try:
            probe_count = int(data.get("probe_count", 0) or 0)
        except (TypeError, ValueError):
            probe_count = 0
        return cls(
            gap=bool(data.get("gap", False)),
            gap_since=str(data.get("gap_since", "") or ""),
            gap_reason=str(data.get("gap_reason", "") or ""),
            probe_count=max(0, probe_count),
            last_success_date=normalize_date(data.get("last_success_date")),
            data_ok_date=normalize_date(data.get("data_ok_date")),
        )


def _is_trade_day(now: datetime, is_trade_day_fn=None) -> bool:
    if is_trade_day_fn is not None:
        return bool(is_trade_day_fn(now))
    from domain.calendar import is_trade_day
    return bool(is_trade_day(now))


def _stamp(now: datetime = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d%H%M%S")


def _issue_kinds(report):
    """取 issue_type 列表；报告为 None/结构异常时返回 None（=不可用）。"""
    if report is None:
        return None
    try:
        if isinstance(report, dict):
            issues = report.get("issues")
            if issues is None:
                return None
            return [str((i or {}).get("issue_type", "")) for i in issues]
        return [str(getattr(i, "issue_type", "")) for i in report.issues]
    except Exception:
        return None
