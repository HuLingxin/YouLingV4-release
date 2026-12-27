# -*- coding: utf-8 -*-
"""实时行情多源兜底链 + 快照新鲜度校验。

为什么需要它
------------
mootdx 的 `Quotes.factory(market="std")` 不指定 server 时用的是 mootdx 持久化的
BESTIP（`~/.mootdx/config.json`）。公开行情服务器里存在「端口开放但不供数」的僵尸机，
一旦被写进 BESTIP，`quotes()` 就会**一直返回空且不抛异常** —— 盘中 L3 实时确认会把
所有信号判为「未确认」丢弃，表现为「确无命中」的静默误报。
同一类僵尸机在请求内部还会做重试（实测 58.63.254.219 一次 quotes() 卡 43s），
所以每个源都必须有硬预算，否则一次盘中扫描就被拖垮。

本模块只做两件事
----------------
1. `RealtimeChain`：按序尝试多个行情源，首个「非空且快照新鲜」的源胜出；
   全部失败返回空 dict，并把尝试轨迹写进 `report`（上层据此「不推 + 顺延补推」）。
2. `snapshot_stale()`：盘中按快照自带时间戳判断是否陈旧（防拿昨日快照当今日）。
"""
import re
import threading
import time
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple


# 交易时段（当日分钟数）：集合竞价 09:15 起算，午休 11:30~13:00，收盘 15:00
SESSION_AM = (9 * 60 + 15, 11 * 60 + 30)
SESSION_PM = (13 * 60, 15 * 60)
# 盘中判「快照落后」的容忍度：行情服务器偶尔会晚几拍，15 分钟内都算正常
DEFAULT_STALE_TOL_S = 900
# 快照时间「超前」容忍度：客户端时钟略快是正常的，超过 10 分钟超前说明快照
# 不是当前时段（例如下午 13:30 还返回上一交易日 15:00 的收盘快照）→ 判陈旧。
DEFAULT_FUTURE_TOL_S = 600
# 单源硬预算（秒）：僵尸机请求内部会重试几十秒，超预算即放弃该源
DEFAULT_SOURCE_BUDGET_S = 10.0
# 单源成功结果的内存缓存（秒）
DEFAULT_CACHE_TTL_S = 30

_TIME_ONLY = re.compile(r"^(\d{1,2}):(\d{1,2}):(\d{1,2})(?:\.\d+)?$")
_DATE_TIME = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})[ T]+(\d{1,2}):(\d{1,2}):(\d{1,2})")


def _valid_hms(h: int, mi: int, se: int) -> bool:
    return 0 <= h <= 23 and 0 <= mi <= 59 and 0 <= se <= 59


def parse_snapshot_time(value) -> Tuple[str, Optional[int]]:
    """快照时间戳 → (YYYYMMDD 或 "", 当日秒数)。

    兼容三类输入：
      - TDX 报价 servertime："15:30:26.196"（只有时刻，无日期）
      - 带日期的行情快照："20260910 15:00:05"（部分数据源）
      - 已经是当日秒数的 int/float
    无法解析时（含 TDX 停牌/异常返回的 "0"、空串）返回 ("", None)。
    """
    if value is None or isinstance(value, bool):
        return "", None
    if isinstance(value, (int, float)):
        sec = int(value)
        return ("", sec) if 0 < sec < 86400 else ("", None)
    s = str(value).strip()
    if not s or s in ("0", "0.0"):
        return "", None
    m = _DATE_TIME.match(s)
    if m:
        y, mo, d, h, mi, se = (int(x) for x in m.groups())
        if not _valid_hms(h, mi, se):
            return "", None
        return "%04d%02d%02d" % (y, mo, d), h * 3600 + mi * 60 + se
    m = _TIME_ONLY.match(s)
    if m:
        h, mi, se = (int(x) for x in m.groups())
        if not _valid_hms(h, mi, se):
            return "", None
        return "", h * 3600 + mi * 60 + se
    digits = re.sub(r"\D", "", s)
    if len(digits) >= 8 and digits[:2] in ("19", "20"):
        y, mo, d = int(digits[0:4]), int(digits[4:6]), int(digits[6:8])
        rest = digits[8:14].ljust(6, "0")
        h, mi, se = int(rest[0:2]), int(rest[2:4]), int(rest[4:6])
        if _valid_hms(h, mi, se) and 1 <= mo <= 12 and 1 <= d <= 31:
            return "%04d%02d%02d" % (y, mo, d), h * 3600 + mi * 60 + se
        return "", None
    if len(digits) >= 6:
        h, mi, se = int(digits[0:2]), int(digits[2:4]), int(digits[4:6])
        if _valid_hms(h, mi, se):
            return "", h * 3600 + mi * 60 + se
    return "", None


def expected_snapshot_minute(now: datetime = None) -> Optional[int]:
    """盘中「最新快照应该是什么时刻」（当日分钟数）；非交易时段返回 None（不判定）。

    午休夹到 11:30（上午最后一笔），盘后夹到 15:00；盘前/盘后/周末/节假日返回 None——
    这些时段行情源返回上一交易日快照是正常的，拿它判陈旧会误杀。
    """
    now = now or datetime.now()
    try:
        from domain.calendar import is_trade_day
        if not is_trade_day(now):
            return None
    except Exception:
        return None
    hm = now.hour * 60 + now.minute
    if hm < SESSION_AM[0] or hm > SESSION_PM[1]:
        return None
    if hm <= SESSION_AM[1]:
        return max(hm, SESSION_AM[0])
    if hm < SESSION_PM[0]:
        return SESSION_AM[1]
    return min(hm, SESSION_PM[1])


def snapshot_stale(value, now: datetime = None,
                   tol_s: int = DEFAULT_STALE_TOL_S,
                   future_tol_s: int = DEFAULT_FUTURE_TOL_S) -> Optional[bool]:
    """快照是否陈旧：True 陈旧 / False 新鲜 / None 无法判定。

    - 带日期的快照：日期不等于今天 → 直接判陈旧；
    - 只有时刻的快照（TDX servertime）：比参照时刻落后超过 tol_s 秒，或超前超过
      future_tol_s 秒（意味着它不属于当前时段，如下午拿到上一交易日的收盘快照）→ 判陈旧；
    - 非交易时段、或时间戳不可解析 → None，交给调用方按「不判定」处理。
    """
    now = now or datetime.now()
    ref = expected_snapshot_minute(now)
    if ref is None:
        return None
    date_s, sec = parse_snapshot_time(value)
    if date_s and date_s != now.strftime("%Y%m%d"):
        return True
    if sec is None:
        return None
    drift = ref * 60 - sec
    return drift > tol_s or drift < -future_tol_s


class RealtimeChain:
    """多源实时行情兜底：按序尝试，首个「非空且快照新鲜」的源胜出。

    源契约：`callable(codes) -> dict | (dict, meta)`。
    meta 可带 "servertime" / "snapshot_time" / "server"，用于新鲜度校验与日志。
    单源调用跑在独立线程里并设硬预算，僵尸机卡住不会拖住调用方。
    """

    def __init__(self, sources: List[Tuple[str, Callable]],
                 cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
                 source_budget_s: float = DEFAULT_SOURCE_BUDGET_S,
                 log: Callable = None, now_fn: Callable = None):
        self._sources = list(sources or [])
        self._ttl = float(cache_ttl_s)
        self._budget = float(source_budget_s)
        self._log = log
        self._now = now_fn or datetime.now      # 可注入，便于测试盘中/非盘中口径
        self._lock = threading.RLock()
        self._cache: Dict[str, dict] = {}
        self._cache_ts = 0.0
        self.source = ""
        self.report: dict = {}

    # ── 公共 API ──

    def invalidate(self):
        """清空成功结果缓存（数据源切换/强制刷新时调用）。"""
        with self._lock:
            self._cache, self._cache_ts, self.source = {}, 0.0, ""

    def get_quotes(self, codes, force: bool = False) -> dict:
        """取实时行情；全部源失败返回 {}（绝不返回旧快照冒充当前行情）。"""
        codes = [c for c in (codes or []) if c]
        if not codes:
            return {}
        started = time.time()
        with self._lock:
            if (not force and self._cache and started - self._cache_ts < self._ttl
                    and all(c in self._cache for c in codes)):
                return self._cache

        attempts = []
        for name, fn in self._sources:
            quotes, meta, why = self._call(name, fn, codes)
            if quotes:
                snap = (meta or {}).get("snapshot_time") or (meta or {}).get("servertime")
                stale = snapshot_stale(snap, now=self._now())
                if stale is True:
                    attempts.append({"source": name, "status": "stale", "rows": len(quotes),
                                     "snapshot": str(snap or "")})
                    self._note("[实时] %s 快照陈旧(%s)，改试下一个源" % (name, snap))
                    continue
                with self._lock:
                    self._cache = dict(quotes)
                    self._cache_ts = started
                    self.source = name
                    self.report = {"ok": True, "source": name, "rows": len(quotes),
                                   "requested": len(codes), "meta": dict(meta or {}),
                                   "attempts": attempts, "ts": started}
                return quotes
            attempts.append({"source": name, "status": why, "rows": 0})
            self._note("[实时] %s 无数据(%s)，改试下一个源" % (name, why))

        with self._lock:
            self.report = {"ok": False, "source": "", "rows": 0, "requested": len(codes),
                           "attempts": attempts, "ts": started}
        return {}

    def describe_failure(self) -> str:
        """把最近一次失败的尝试轨迹压成一行，供日志/推送原因说明。"""
        rep = self.report or {}
        parts = ["%s(%s)" % (a.get("source", "?"), a.get("status", "?"))
                 for a in (rep.get("attempts") or [])]
        return " → ".join(parts)

    # ── 内部 ──

    def _call(self, name: str, fn: Callable, codes: list):
        """调用单个源（带硬预算），返回 (quotes, meta, 失败原因)。"""
        box: dict = {}

        def _run():
            try:
                box["r"] = fn(list(codes))
            except Exception as e:      # 单源异常不得中断兜底链
                box["err"] = "%s: %s" % (type(e).__name__, e)

        th = threading.Thread(target=_run, name="rt-src-%s" % name, daemon=True)
        th.start()
        th.join(self._budget)
        if th.is_alive():
            # 线程不会被真正杀掉：让它在后台自然结束（源内部还有自己的批间截止检查）
            return {}, None, "timeout>%gs" % self._budget
        if "err" in box:
            return {}, None, box["err"]
        result = box.get("r")
        if isinstance(result, tuple):
            result = list(result) + [None, None]
            quotes, meta = result[0], result[1]
        else:
            quotes, meta = result, None
        if not quotes:
            return {}, meta, "empty"
        return quotes, meta, ""

    def _note(self, msg: str):
        if callable(self._log):
            try:
                self._log(msg)
            except Exception:
                pass
