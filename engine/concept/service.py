# -*- coding: utf-8 -*-
"""概念板块追踪的编排层：盘中刷新 / 当日定稿 / 每周成分校核 / 历史回填。
【特殊备注：可回滚·概念追踪】

取数优先级（docs/plan-concept-tracker.md 第 3 节）：

- 当日涨跌幅（排序/绘图）：官方板块指数快照（846 个板块 2 个请求实测 1.43s）→
  等权自算（官方全市场个股快照 1 次请求 4.6s + 本地聚合）→ 本地实时行情
- 板块目录与成分：官方 → 本地 QMT 补空 → 随包兜底快照
- 历史：官方指数历史 K 线（权威、需要 Key）→ 本地日线自算等权（离线可用）
- 缺日自愈：``days/`` 断档（末尾断档 / 中间有洞）时补历史（``heal_gaps``）——最近一个
  已收盘交易日走官方快照（2 个请求、秒级），更早的缺口逐板块取官方指数历史

三条硬边界：

1. **盘中值只写 intraday.json**，绝不写 days/。收盘前它是半日口径，落进历史会让
   第二天回看时把 10:30 的涨幅当成那天的收盘涨幅。
2. **回填跳过今天**。官方历史接口会把「当日进行中」的那根 bar 一起返回，直接写进
   days/ 同样会污染；今天的值由 finalize 在盘后定稿。
3. **自愈也跳过今天**（只补到昨天）。今天必须由 ``finalize`` 定稿——它带等权校核值，
   自愈写进去的快照值会把这道校核顶掉。
"""
from __future__ import annotations

import itertools
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from domain.calendar import is_trade_day, needed_data_date, previous_trade_day

from engine.turnover_ranking import normalize_code

from . import compute as cp
from . import config as ccfg
from . import registry as rg
from . import store
from .fuyao import FuyaoClient, FuyaoError


def today_text(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d")


def _parse_stamp(text) -> Optional[datetime]:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(text or "").strip(), fmt)
        except (TypeError, ValueError):
            continue
    return None


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def latest_closed_day(now: datetime) -> str:
    """官方**指数快照**此刻对应的是哪一天的收盘值（快照没有日期参数）。

    - 非交易日 / 开盘前（<09:30）：最近一个已收盘交易日（快照给的正是它的收盘值）；
    - 收盘后（>=15:05）：今天已经收盘；
    - 盘中与午休：返回空串 —— 这一刻快照给的是**今天的实时值**，它不等于任何一天的
      收盘值，拿去补历史会把今天 10:30 的涨幅写成昨天的收盘涨幅。
    """
    if not is_trade_day(now):
        return previous_trade_day(now).strftime("%Y%m%d")
    hm = now.hour * 100 + now.minute
    if hm >= 1505:
        return now.strftime("%Y%m%d")
    if hm < 930:
        return previous_trade_day(now).strftime("%Y%m%d")
    return ""


def missing_trade_days(have: Sequence[str], target: str, before: str) -> List[str]:
    """``have``（已有交易日，升序）里缺的交易日：自首个已有日起到 ``target``，且早于 ``before``。

    从**第一个**文件扫而不是只看末位：断档不止「末尾少几天」——只写了当天的盘后定稿
    而中间某天没开机，就会在中间留洞（例如有 9/22、9/24 却没 9/23）。只有一条历史也
    扫不出东西：装机的起点就是首个文件，之前的日期归「回填」。
    """
    have = [str(d) for d in (have or ()) if str(d or "").strip()]
    if not have:
        return []
    try:
        day = datetime.strptime(have[0], "%Y%m%d")
        end = datetime.strptime(str(target), "%Y%m%d")
    except (TypeError, ValueError):
        return []
    known = set(have)
    out: List[str] = []
    while day <= end:
        text = day.strftime("%Y%m%d")
        if text >= str(before):
            break
        if text not in known and is_trade_day(day):
            out.append(text)
        day += timedelta(days=1)
    return out


def bars_to_pct(bars: Iterable[dict], skip_from: str = "") -> List[Tuple[str, float]]:
    """官方历史 K 线 -> ``[(date, pct)]``；``skip_from`` 起的日期整段丢弃。

    官方只给 OHLC、没有「前收盘」，所以涨跌幅用相邻两根的收盘价比；序列首根没有
    前收盘，不出行。``skip_from`` 用来丢「当日进行中」的那根 bar（见模块头第 2 条）。
    """
    out: List[Tuple[str, float]] = []
    prev_close = None
    for bar in (bars or ()):
        try:
            date = datetime.fromtimestamp(int(bar["date_ms"]) / 1000).strftime("%Y%m%d")
        except (KeyError, TypeError, ValueError, OSError):
            continue
        close = bar.get("close_price")
        pct = cp.pct_between(close, prev_close)
        try:
            prev_close = float(close)
        except (TypeError, ValueError):
            prev_close = None
        if pct is None or (skip_from and date >= skip_from):
            continue
        out.append((date, pct))
    return out


def _intraday_delta(prev: Optional[dict], payload: dict) -> dict:
    """与上一轮盘中快照比：官方口径有几个板块的值变了（界面判「数据是不是活的」）。

    只有同一天、且两边都有值时才比；没有上一轮（或跨了交易日）就给 None，由界面隐去。
    报 0/M 就是「这一轮一个板块都没变」——盘中若连续几轮都是 0，说明拿到的很可能不是
    实时值（响应里的 timestamp 只是**服务端返回时刻**，证明不了实时）。
    """
    blank = {"prev_ts": "", "changed": None, "compared": 0}
    if not isinstance(prev, dict) or not prev.get("rows"):
        return dict(blank)
    if str(prev.get("date") or "") != str(payload.get("date") or ""):
        return dict(blank)
    old: Dict[str, float] = {}
    for r in prev.get("rows") or ():
        code = str((r or {}).get("thscode") or "").upper()
        val = (r or {}).get("pct")
        if not code or val is None:
            continue
        try:
            old[code] = float(val)
        except (TypeError, ValueError):
            continue
    if not old:
        return dict(blank)
    changed = compared = 0
    for r in payload.get("rows") or ():
        code = str((r or {}).get("thscode") or "").upper()
        val = (r or {}).get("pct")
        if code not in old or val is None:
            continue
        try:
            cur = float(val)
        except (TypeError, ValueError):
            continue
        compared += 1
        if abs(cur - old[code]) > 1e-9:
            changed += 1
    if not compared:
        return dict(blank)
    return {"prev_ts": str(prev.get("ts") or ""), "changed": changed,
            "compared": compared}


class ConceptService:
    """概念追踪的统一入口（UI / 调度 / 命令行脚本共用）。"""

    def __init__(self, registry=None, client=None, provider=None, quotes_fetcher=None,
                 root=None, log=None, now=None):
        self._registry = registry
        self._client = client
        self._provider = provider
        self._quotes_fetcher = quotes_fetcher
        self._root = root
        self._log_cb = log
        self._now = now
        self._missing_codes = None
        # 最近一次官方板块指数快照的服务端响应时刻（毫秒）：界面显示「采集 HH:MM:SS」用
        self.official_ts_ms = None

    # ── 基础设施 ────────────────────────────────────────────────────────────
    def _now_dt(self) -> datetime:
        return (self._now or datetime.now)()

    def _log(self, msg: str) -> None:
        if self._log_cb is not None:
            try:
                self._log_cb(msg)
            except Exception:
                pass

    @property
    def client(self) -> Optional[FuyaoClient]:
        """官方客户端（没配 Key 时 None）——界面用它判断「官方源是否可用」。"""
        return self._client

    @property
    def registry(self):
        """板块目录（懒加载：官方目录 → 缓存 → 本地 QMT 补空 → 随包快照）。"""
        if self._registry is None:
            self._registry = rg.ensure_registry(
                client=self._client, logger=self._log, path=store.boards_path(self._root),
                fallback_path=store.fallback_boards_path(self._root))
        return self._registry

    def reload_registry(self):
        self._registry = None
        return self.registry

    def member_codes(self) -> List[str]:
        """全部板块的成分股去重（6 位代码，用于本地行情/日线兜底）。"""
        if self._missing_codes is None:
            codes = set()
            for b in self.registry:
                for m in b.members:
                    code = cp.norm_code(m)
                    if code:
                        codes.add(code)
            self._missing_codes = sorted(codes)
        return self._missing_codes

    # ── 行情 ────────────────────────────────────────────────────────────────
    def fetch_pct(self) -> Tuple[Dict[str, float], str, set]:
        """全市场当日涨跌幅 ``{6 位代码: pct}``、来源标识、以及**上市首日**的代码集合。

        上市首日的代码要单独交出去：它们的涨跌幅是对发行价算的，官方指数不计入
        板块等权（见 ``compute.is_listing_day``），不能混进均值。
        """
        if self._client is not None:
            try:
                rows = self._client.stock_snapshot(limit=ccfg.FULL_MARKET_LIMIT, offset=0)
            except FuyaoError as e:
                self._log("[概念追踪] 官方全市场快照失败，改用本地行情：%s" % e)
            else:
                pct = {}
                for r in rows:
                    code = cp.norm_code(r.get("thscode") or r.get("ticker"))
                    val = cp.pick_pct(r)
                    if code and val is not None:
                        pct[code] = val
                if pct:
                    skip = cp.listing_day_codes(rows)
                    if skip:
                        self._log("[概念追踪] 剔除 %d 只上市首日新股（涨跌幅按发行价算）：%s"
                                  % (len(skip), "、".join(sorted(skip)[:8])))
                    return pct, "fuyao-snapshot", skip
                self._log("[概念追踪] 官方全市场快照返回 0 条，改用本地行情")
        return self._local_pct()

    def _local_pct(self) -> Tuple[Dict[str, float], str, set]:
        """本地实时行情兜底（Mootdx / PyTdx，由注入的取数器决定）。"""
        codes = self.member_codes()
        if not codes:
            return {}, "", set()
        getter = self._quotes_fetcher or getattr(self._provider, "get_realtime_quotes", None)
        if not callable(getter):
            return {}, "", set()
        try:
            quotes = getter(codes) or {}
        except Exception as e:
            self._log("[概念追踪] 本地实时行情失败：%s" % e)
            return {}, "", set()
        pct = {}
        skip = set()
        for code, quote in (quotes or {}).items():
            key = cp.norm_code(code)
            if not key:
                continue
            try:
                price = float(quote.get("price") or 0.0)
                prev = float(quote.get("prev_close") or 0.0)
            except (TypeError, ValueError, AttributeError):
                continue
            if price > 0 and prev > 0:
                pct[key] = (price / prev - 1.0) * 100.0
            # 本地行情若带开盘价，同一套判据也适用（首日的「昨收」同样是发行价）
            if cp.is_listing_day(quote):
                skip.add(key)
        return pct, ("local-realtime" if pct else ""), skip

    def pct_for_codes(self, thscodes) -> Tuple[Dict[str, float], str, set]:
        """指定股票（如某板块成分股）的当日涨跌幅 → ({6位代码: pct}, 来源, 上市首日集合)。

        与 fetch_pct 的区别：只向同花顺要这几只的快照（每批 500 只，约 0.2 秒），
        不为一个板块去拉全市场 5575 只（约 5.5 秒）。无 Key 时退回本地实时行情。
        """
        codes, seen = [], set()
        for c in (thscodes or ()):
            s = str(c or "").strip().upper()
            if s and s not in seen:
                seen.add(s)
                codes.append(s)
        if not codes:
            return {}, "", set()
        if self._client is not None:
            try:
                rows = self._client.stock_snapshot(thscodes=codes)
            except FuyaoError as e:
                self._log("[概念追踪] 官方成分股快照失败，改用本地行情：%s" % e)
            else:
                pct = {}
                for r in rows:
                    code = cp.norm_code(r.get("thscode") or r.get("ticker"))
                    val = cp.pick_pct(r)
                    if code and val is not None:
                        pct[code] = val
                if pct:
                    return pct, "fuyao-snapshot", cp.listing_day_codes(rows)
                self._log("[概念追踪] 官方成分股快照返回 0 条，改用本地行情")
        six = [c for c in (cp.norm_code(x) for x in codes) if c]
        getter = self._quotes_fetcher or getattr(self._provider, "get_realtime_quotes", None)
        if callable(getter) and six:
            try:
                quotes = getter(six) or {}
            except Exception as e:
                self._log("[概念追踪] 本地成分股行情失败：%s" % e)
                quotes = {}
            pct, skip = {}, set()
            for code, quote in quotes.items():
                key = cp.norm_code(code)
                if not key:
                    continue
                try:
                    price = float(quote.get("price") or 0.0)
                    prev = float(quote.get("prev_close") or 0.0)
                except (TypeError, ValueError, AttributeError):
                    continue
                if price > 0 and prev > 0:
                    pct[key] = (price / prev - 1.0) * 100.0
                if cp.is_listing_day(quote):
                    skip.add(key)
            if pct:
                return pct, "local-realtime", skip
        return {}, "", set()

    def official_index_pct(self) -> Dict[str, float]:
        """官方板块指数当日涨跌幅（**当日排序/绘图主源**）；无 Key / 失败时返回空表。

        实测 846/854 个板块、2 个请求 1.43s——比「全市场个股快照 + 等权自算」快 3 倍，
        且与 ``days/`` 里的历史点同口径（回填优先用官方指数历史）。成功时把服务端响应
        时刻记在 ``self.official_ts_ms``（界面显示「采集 HH:MM:SS」）。
        """
        self.official_ts_ms = None
        if self._client is None or not len(self.registry):
            return {}
        try:
            snap = self._client.index_snapshot(self.registry.keys())
        except FuyaoError as e:
            self._log("[概念追踪] 官方指数快照失败，改用等权自算：%s" % e)
            return {}
        self.official_ts_ms = getattr(self._client, "last_ts_ms", None)
        out = {}
        for code, row in snap.items():
            val = cp.pick_pct(row)
            if val is not None:
                out[str(code).upper()] = val
        return out

    # ── 当日快照 / 定稿 ─────────────────────────────────────────────────────
    def snapshot(self, save: bool = True, now: Optional[datetime] = None,
                 with_equal: bool = False, rank: str = "auto") -> dict:
        """算当日全板块涨跌幅；落盘 intraday.json。失败返回 ``{"error": ...}``。

        ``rank="auto"``（默认）：**官方板块指数优先**当排序/绘图的 ``pct``——
        846 个板块 2 个请求实测 1.43s，比等权自算那条路（先取全市场个股快照 4.6s）
        快 3 倍，而且与 ``days/`` 里的历史点同口径（回填优先用官方指数历史）。
        官方取不到（无 Key / 网络失败）自动退回等权自算，不整轮失败。

        ``with_equal=True``：另外算全部板块的等权自算值（``equal_pct``）供校核——
        要多花一次全市场个股快照，所以只有盘后定稿（``finalize``）开；盘中每 2 分钟
        的快路径不开，此时 ``equal_pct`` 为 None、不产出「成分疑似过期」标记。
        """
        now = now or self._now_dt()
        reg = self.registry
        if not len(reg):
            return {"error": "no_boards", "hint": "没有板块目录（无缓存 / 无 Key / 无随包快照）"}
        official: Dict[str, float] = {}
        if rank in ("auto", "official"):
            official = self.official_index_pct()
        pct, source, skip = {}, "", set()
        if with_equal or not official or rank == "equal":
            pct, source, skip = self.fetch_pct()
            if not pct and not official:
                return {"error": "no_quotes", "hint": "全市场行情不可用（官方与本地都取不到）"}
            if not pct:
                # 官方口径拿到了、等权只是补充口径 → 取不到个股行情不该让整轮失败
                self._log("[概念追踪] 等权自算取不到个股行情，本轮只出官方口径")
        rows = cp.build_rows([b.to_dict() for b in reg], pct, official, skip_codes=skip)
        try:
            prev = store.load_intraday(self._root)
        except Exception:
            prev = None
        payload = {
            "date": today_text(now),
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "source": "fuyao-index" if official else source,
            "official_source": "fuyao-index" if official else "",
            "equal_source": source if pct else "",
            "vendor_ts": self.official_ts_ms if official else None,
            "boards": len(reg),
            "quoted_boards": sum(1 for r in rows if r["pct"] is not None),
            "listing_day_members": len(skip),
            "rows": rows,
        }
        payload.update(_intraday_delta(prev, payload))
        if save:
            store.save_intraday(payload, root=self._root)
        return payload

    def finalize(self, now: Optional[datetime] = None) -> dict:
        """盘后定稿：把当日值写进 ``days/{date}.json``（同一天重写就是覆盖）。

        带 ``with_equal=True``：多花一次全市场个股快照，换来等权自算值一起落盘，
        界面两个口径都能看、还能对出「成分疑似过期」。
        """
        payload = self.snapshot(save=False, now=now, with_equal=True)
        if payload.get("error"):
            self._log("[概念追踪] 当日定稿失败：%s" % payload.get("error"))
            return payload
        store.save_day(payload["date"], payload["rows"], source=payload["source"],
                       root=self._root, ts=payload["ts"])
        self._log("[概念追踪] 当日定稿 %s：%d 个板块有值（来源 %s）"
                  % (payload["date"], payload["quoted_boards"], payload["source"]))
        return payload

    def latest_rows(self) -> List[dict]:
        """当前该显示的当日明细：今天就用盘中快照，否则用最近一天的定稿。"""
        today = today_text(self._now_dt())
        snap = store.load_intraday(self._root)
        if isinstance(snap, dict) and str(snap.get("date")) == today and snap.get("rows"):
            return list(snap["rows"])
        day = store.latest_day(self._root)
        if isinstance(day, dict):
            return list(day.get("boards") or [])
        return []

    def movers(self, n: int = 5) -> Dict[str, List[dict]]:
        return cp.top_movers(self.latest_rows(), n=n)

    # ── 每周成分校核 ────────────────────────────────────────────────────────
    def constituents_due(self, now: Optional[datetime] = None) -> bool:
        """距上次成分校核是否已满 ``CONSTITUENT_REFRESH_DAYS`` 天（没记录过就是该做）。"""
        stamps = store.load_stamps(self._root)
        last = _parse_stamp(stamps.get("constituents"))
        if last is None:
            return True
        return (now or self._now_dt()) - last >= timedelta(days=int(ccfg.CONSTITUENT_REFRESH_DAYS))

    def refresh_constituents(self, subset: Optional[Sequence[str]] = None,
                             progress: Optional[Callable] = None,
                             stop: Optional[Callable[[], bool]] = None) -> dict:
        """逐个板块拉官方成分 → 更新缓存 + 变更流水 + 刷新时间戳。"""
        reg = self.registry
        if self._client is None:
            return {"error": "no_client", "hint": "未配置同花顺 API Key"}
        if not len(reg):
            return {"error": "no_boards"}
        when = self._now_dt().strftime("%Y-%m-%d %H:%M:%S")
        changes = rg.fill_official_members(self._client, reg, subset=subset,
                                          progress=progress, when=when, stop=stop)
        saved = reg.save(store.boards_path(self._root), source=reg.source,
                         on_error=lambda p, e: self._log("[概念追踪] 板块缓存写入失败：%s" % e))
        if changes:
            store.append_changes(changes, root=self._root)
            for c in changes[:20]:
                self._log("[概念追踪] 成分变更 %s(%s)：%d → %d（增 %d 减 %d）"
                          % (c["name"], c["thscode"], c["old_n"], c["new_n"],
                             len(c["added"]), len(c["removed"])))
        store.save_stamp("constituents", when, root=self._root)
        self._log("[概念追踪] 成分校核完成：%d 个板块，%d 个有成分，变更 %d 个"
                  % (len(reg), len(reg.with_members()), len(changes)))
        return {"total": len(reg), "with_members": len(reg.with_members()),
                "changed": len(changes), "saved": bool(saved), "ts": when}

    def ensure_constituents(self, progress=None, stop=None) -> dict:
        """按周自动校核（该做才做）；返回 {"skipped": True} 或 refresh 的结果。"""
        if not self.constituents_due():
            return {"skipped": True}
        return self.refresh_constituents(progress=progress, stop=stop)

    # ── 历史 ────────────────────────────────────────────────────────────────
    def backfill(self, sessions: int = ccfg.BACKFILL_SESSIONS,
                 subset: Optional[Sequence[str]] = None,
                 progress: Optional[Callable] = None,
                 stop: Optional[Callable[[], bool]] = None) -> dict:
        """回填历史：优先官方指数历史 K 线，取不到的板块退回本地日线自算等权。

        **跳过今天**：官方历史接口会带上「当日进行中」的那根 bar，写进 days/ 会污染。
        """
        reg = self.registry
        if not len(reg):
            return {"error": "no_boards"}
        now = self._now_dt()
        today = today_text(now)
        targets = [reg.get(t) for t in (subset if subset is not None else reg.keys())]
        targets = [b for b in targets if b is not None and b.members]
        end_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt = end_dt - timedelta(days=int(sessions * 1.6) + 10)
        acc: Dict[str, Dict[str, dict]] = {}
        official_ok = local_ok = failed = 0
        local_series = None
        total = len(targets)
        processed = 0
        for i, b in enumerate(targets, 1):
            if stop is not None and stop():
                break
            processed = i
            series: List[Tuple[str, float]] = []
            used_official = False
            if self._client is not None:
                try:
                    bars = self._client.index_history(b.thscode, _ms(start_dt), _ms(end_dt))
                except FuyaoError as e:
                    bars = None
                    if i <= 3:
                        self._log("[概念追踪] 官方历史失败（%s）：%s" % (b.thscode, e))
                if bars:
                    series = bars_to_pct(bars, skip_from=today)
                    used_official = bool(series)
            if series:
                official_ok += 1
            else:
                if local_series is None:
                    local_series = self._local_history(sessions)
                series = [(d, v) for d, v in
                          sorted((local_series.get(b.thscode) or {}).items()) if d < today]
                if series:
                    local_ok += 1
                else:
                    failed += 1
            src = "fuyao-index" if official_ok and used_official else "local"
            for date, pct in series:
                acc.setdefault(date, {})[b.thscode] = {
                    "thscode": b.thscode, "name": b.name, "family": b.family,
                    "members": len(b.members), "pct": pct, "source": src,
                }
            if progress is not None:
                try:
                    progress(i, total, b, None)
                except Exception:
                    pass
        written = 0
        for date, boards in sorted(acc.items()):
            store.save_day(date, [boards[k] for k in sorted(boards)],
                           source="fuyao-index", root=self._root)
            written += 1
        store.save_stamp("backfill", root=self._root)
        self._log("[概念追踪] 历史回填完成：%d 个交易日、%d/%d 个板块"
                  "（官方 %d、本地 %d、失败 %d）"
                  % (written, processed, total, official_ok, local_ok, failed))
        return {"days": written, "boards": total, "processed": processed,
                "official": official_ok, "local": local_ok, "failed": failed}

    def _local_history(self, sessions: int) -> Dict[str, Dict[str, float]]:
        """本地日线自算：``{thscode: {date: pct}}``（用等权序列，缺行情按 0 计入分母）。"""
        provider = self._provider
        getter = getattr(provider, "get_kline", None)
        if not callable(getter):
            return {}
        codes = self.member_codes()
        closes: Dict[str, Dict[str, float]] = {}
        for code in codes:
            try:
                df = getter(code, int(sessions) + 2)
            except Exception:
                continue
            if df is None or len(df) < 2:
                continue
            try:
                dates = [str(d) for d in df["date"]]
                values = [float(c) for c in df["close"]]
            except Exception:
                continue
            closes[code] = dict(zip(dates, values))
        if not closes:
            return {}
        axis = sorted({d for bars in closes.values() for d in bars})
        out: Dict[str, Dict[str, float]] = {}
        for b in self.registry:
            if not b.members:
                continue
            rows = cp.equal_weight_series(b.members, closes, axis)
            out[b.thscode] = {r["date"]: r["pct"] for r in rows if r["pct"] is not None}
        return out

    def history_matrix(self, thscodes: Sequence[str],
                       sessions: Optional[int] = None) -> Dict[str, List[Tuple[str, Optional[float]]]]:
        """给界面用：一次读盘拿多个板块的 ``[(date, pct)]``。"""
        dates = None
        if sessions:
            all_dates = store.day_dates(self._root)
            dates = all_dates[-int(sessions):]
        return store.series_matrix(thscodes, dates=dates, root=self._root)

    def history_dates(self, sessions: Optional[int] = None) -> List[str]:
        dates = store.day_dates(self._root)
        return dates[-int(sessions):] if sessions else dates

    # ── 缺日自愈（days/ 断档）────────────────────────────────────────────────
    def gap_days(self, now: Optional[datetime] = None) -> List[str]:
        """``days/`` 里缺的交易日（升序；**不含今天**——今天由 finalize 定稿）。

        「缺」既包括末尾断档（机器休眠错过盘后定稿），也包括**中间的洞**（只写了当天的
        定稿、中间某天没开机）。返回空表有两种含义：没有断档，或者**一个历史文件都没有**
        （首次装机 → 交给「回填」做 130 个交易日的全量；这里不做，免得一进页面跑 854 个请求）。
        """
        dates = store.day_dates(self._root)
        if not dates:
            return []
        now = now or self._now_dt()
        return missing_trade_days(dates, needed_data_date(now), today_text(now))

    def heal_gaps(self, now: Optional[datetime] = None,
                  progress: Optional[Callable] = None,
                  concurrency: Optional[int] = None) -> dict:
        """补上 ``days/`` 断档的交易日（官方口径），返回统计。

        - 最近一个**已收盘**交易日：官方板块指数快照 2 个请求秒级拿到（``latest_closed_day``
          判它此刻是否等于某一天的收盘值——盘中/午休返回空串，那一刻快照是今天的实时值）；
        - 更早的缺口：逐板块官方指数历史，**窗口只覆盖缺口**（不是回填那 130 个交易日），
          默认 ``config.HEAL_CONCURRENCY`` 路并发；
        - 永不写今天：今天必须由 ``finalize`` 定稿（它带等权校核值）。
        """
        now = now or self._now_dt()
        gap = self.gap_days(now)
        if not gap:
            return {"skipped": "no_gap", "date": today_text(now)}
        if self._client is None:
            return {"error": "no_client", "gap": len(gap),
                    "hint": "未配置同花顺 API Key；断档只能靠「回填」补"}
        if not len(self.registry):
            return {"error": "no_boards", "gap": len(gap)}

        filled: List[str] = []
        snap_day = latest_closed_day(now)
        if snap_day and snap_day == gap[-1]:
            official = self.official_index_pct()
            if official:
                rows = cp.build_rows([b.to_dict() for b in self.registry], {}, official)
                store.save_day(snap_day, rows, source="fuyao-index", root=self._root)
                filled.append(snap_day)
                gap = gap[:-1]
                self._log("[概念追踪] 补缺 %s：官方指数快照 %d 个板块"
                          % (snap_day, sum(1 for r in rows if r.get("pct") is not None)))
            else:
                self._log("[概念追踪] 补缺 %s：官方快照取不到，改用官方历史" % snap_day)

        written = ok = failed = 0
        if gap:
            written, ok, failed = self._fill_history(gap, today_text(now),
                                                     progress, concurrency)
        days = len(filled) + written
        if not days:
            return {"skipped": "no_data", "gap": len(gap) + len(filled),
                    "hint": "官方历史取不到这几个交易日（见日志）"}
        store.save_stamp("heal", root=self._root)
        self._log("[概念追踪] 缺口补齐：%d 个交易日（快照 %d、官方历史 %d；"
                  "%d/%d 个板块有历史，失败 %d）"
                  % (days, len(filled), written, ok, len(self.registry), failed))
        return {"gap": days, "days": days, "snapshot": filled,
                "boards": len(self.registry), "failed": failed}

    def _fill_history(self, gap: Sequence[str], today: str,
                      progress: Optional[Callable] = None,
                      concurrency: Optional[int] = None) -> Tuple[int, int, int]:
        """逐板块取官方指数历史补 ``gap`` → ``(写盘天数, 成功板块数, 失败板块数)``。

        窗口从缺口首日前 20 个自然日起（要拿缺口首日的**前收盘**才算得出涨跌幅），
        不重取回填那 130 个交易日。``concurrency`` 默认 ``config.HEAL_CONCURRENCY``。
        """
        boards = [b for b in self.registry if b.members]
        if not boards:
            return 0, 0, 0
        try:
            start_dt = datetime.strptime(gap[0], "%Y%m%d") - timedelta(days=20)
            end_dt = datetime.strptime(gap[-1], "%Y%m%d") + timedelta(days=1)
        except (TypeError, ValueError, IndexError):
            return 0, 0, 0
        hole = set(gap)
        total = len(boards)
        seq = itertools.count(1)

        def _fetch(board):
            """取一只板块的历史（并发路径的原子单元）；顺手报心跳，长任务不至于像卡死。"""
            bars, err = None, ""
            try:
                bars = self._client.index_history(board.thscode, _ms(start_dt), _ms(end_dt))
            except Exception as e:              # 单只失败不拖垮整轮
                err = str(e)
            if progress is not None:
                try:
                    progress(next(seq), total, board, err or None)
                except Exception:
                    pass
            return board, bars, err

        workers = int(ccfg.HEAL_CONCURRENCY if concurrency is None else concurrency)
        if workers > 1 and total > 1:
            with ThreadPoolExecutor(max_workers=min(workers, total)) as pool:
                results = list(pool.map(_fetch, boards))
        else:
            results = [_fetch(b) for b in boards]

        acc: Dict[str, Dict[str, dict]] = {date: {} for date in gap}
        ok = failed = 0
        for board, bars, err in results:
            picked = [(d, v) for d, v in bars_to_pct(bars or (), skip_from=today)
                      if d in hole]
            if not picked:
                failed += 1
                if err and failed <= 3:
                    self._log("[概念追踪] 补缺取不到历史（%s）：%s" % (board.thscode, err))
                continue
            ok += 1
            for date, pct in picked:
                acc[date][board.thscode] = {
                    "thscode": board.thscode, "name": board.name, "family": board.family,
                    "members": len(board.members), "pct": pct, "source": "fuyao-index",
                }
        written = 0
        for date in sorted(acc):
            if not acc[date]:
                continue
            store.save_day(date, [acc[date][k] for k in sorted(acc[date])],
                           source="fuyao-index", root=self._root)
            written += 1
        return written, ok, failed
