# -*- coding: utf-8 -*-
# ═══════════════════════════════════════════════════════════════════════════
#  贪恐指数 V2 · 实验模块 —— 【特殊备注：可整体回滚】
#  · 只加不删：V1（engine/fear_greed.py）与推送的 V1 回退路径原样保留
#  · 不注入 EmotionService 就完全不生效；删掉 engine/emotion/ 即完全复原
#  · 回退步骤见 docs/plan-emotion-intraday-push.md §回滚
# ═══════════════════════════════════════════════════════════════════════════
"""EmotionService —— 贪恐 V2 的统一门面：UI（中栏贪恐条 / V2 面板）与推送都只跟它打交道。

职责边界（为什么单独一层）：
  · 读：close_snapshot()/history() 只读本地产物，毫秒级，UI 线程可直接调；
  · 盘后增量：ensure_history() 走 EmotionEngine.build_history()（全市场抽取，必须后台线程）；
  · 盘中当日值：intraday() 走 intraday.compute_intraday()，带时限缓存（IntradayCache）；
  · 收盘后空档：当日收盘值没算出来之前，display()/push_line() 回放当日的盘中快照
    （_today_intraday()，只读不重算），别退回上一个交易日的值；
  · 文案：push_line() 给出推送顶部的 V2 行；不可用时返回 ""，由调用方回退 V1 文案。
"""

import threading
import time
from datetime import datetime

from . import config, intraday, store


def _fmt_score(score) -> str:
    try:
        return "%.1f" % float(score)
    except (TypeError, ValueError):
        return str(score)


def _date_text(date_text) -> str:
    """快照日期 → 推送文案用的短日期：'20260916' → '09-16'。"""
    text = str(date_text or "")
    if len(text) == 8 and text.isdigit():
        return text[4:6] + "-" + text[6:8]
    return text or "未知日期"


def format_push_line(snap: dict, today: str, tag: str = "") -> str:
    """V2 快照 → 推送顶部的贪恐行（带 trend；盘中/收盘/快照各自标注来源）。

    例：当日贪恐指数(V2)：58.6 偏贪婪 · 强势上升（实时 14:40:12）
    """
    if not snap or snap.get("score") is None:
        return ""
    date_text = str(snap.get("date") or "")
    head = "当日贪恐指数(V2)" if date_text == today else "最近贪恐指数(V2)"
    body = "%s %s" % (_fmt_score(snap.get("score")), snap.get("level") or "")
    for key in ("trend", "cycle"):          # 用户口径：要带 trend（周期一并带上，盘中更有用）
        value = snap.get(key)
        if value:
            body += " · " + str(value)
    conf = snap.get("confidence")
    if isinstance(conf, (int, float)) and conf < 0.999:
        body += "（置信 %.2f）" % conf
    meta = snap.get("meta") or {}
    if meta.get("unreliable"):
        body += " ⚠数据不全"
    if date_text and date_text != today:
        # 不是当日的值必须标出是哪天的（历史上出现过把上一交易日的缓存当实时值）；
        # 已经有来源标签时用「；」并列，别把来源信息挤掉
        stamp = _date_text(date_text) + " 收盘"
        tag = ("%s；%s" % (tag, stamp)) if tag else stamp
    return "%s：%s%s" % (head, body, ("（%s）" % tag) if tag else "")


def recent_push_scores(rows, snapshot_date, count: int = 3):
    """取快照日之前的最近 count 个交易日分数，按日期由近到远返回 [(date, score)]。

    注意是「不含快照当天」：盘中当天值还没落盘；盘后 series 已含当天也不该重复算。
    取 3 个不同的日期（同日多行取最后一条有效分数），缺失/坏值跳过。
    """
    try:
        pivot = str(snapshot_date or "")
        count = int(count or 0)
        if not pivot or count <= 0:
            return []
        by_date = {}
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            date = str(row.get("date") or "")
            if not date or date >= pivot or row.get("score") is None:
                continue
            try:
                score = float(row.get("score"))
            except (TypeError, ValueError):
                continue
            if score != score:
                continue
            by_date[date] = score
        ordered = sorted(by_date, reverse=True)[:count]
        return [(date, by_date[date]) for date in ordered]
    except Exception:
        return []


def format_recent_push_line(rows, snapshot_date, count: int = 3) -> str:
    """前 N 日贪恐分数块（只给日期 + 一位小数分数，不带等级/趋势/周期）。"""
    pairs = recent_push_scores(rows, snapshot_date, count)
    if not pairs:
        return ""
    lines = ["前%d日：" % len(pairs)]
    for date, score in pairs:
        lines.append("%s %s" % (_date_text(date), _fmt_score(score)))
    return "\n".join(lines)


class IntradayCache:
    """盘中 V2 的「带时限缓存 + 有界等待」——语义与 V1 的 LiveIndexCache 完全一致。

    硬保证：推送绝不被它拖慢。规则：
      · 缓存未过期（ttl_s）→ 立即返回（fresh=True）；
      · 过期 → 起后台线程重算，调用方最多等 wait_s 秒；
      · 等到 → 返回新值（fresh=True）；等不到 → 返回上一份并标快照时间（fresh=False）；
      · 一次都没算出来 → 尝试读昨天的落盘值（同日才用）/ 返回 None，由调用方回退。
    """

    def __init__(self, service, ttl_s: float = None, wait_s: float = None, log=None):
        self._service = service
        self.ttl_s = float(config.INTRADAY_TTL_S if ttl_s is None else ttl_s)
        self.wait_s = float(config.INTRADAY_WAIT_S if wait_s is None else wait_s)
        self._log_fn = log
        self._lock = threading.Lock()
        self._result = None
        self._stamp = 0.0
        self._version = 0
        self._attempt = 0
        self._busy = False

    def _say(self, msg: str):
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def _seed_from_disk(self, today: str):
        """首次调用时用落盘的当日快照兜底（进程刚启动、后台还没算完时也能出值）。"""
        snap = self._service.intraday_cached()
        if isinstance(snap, dict) and snap.get("intraday") and str(snap.get("date")) == today:
            self._result = dict(snap)
            self._stamp = 0.0          # 视为过期：立刻触发后台重算，先给一个可用值
            return True
        return False

    def get(self, wait_s: float = None, now: datetime = None):
        """→ (snapshot|None, fresh: bool)；最多阻塞 wait_s 秒（默认 self.wait_s）。"""
        now = now or datetime.now()
        budget = self.wait_s if wait_s is None else max(0.0, float(wait_s))
        with self._lock:
            if self._result is not None and (time.monotonic() - self._stamp) < self.ttl_s:
                return dict(self._result), True
            if self._result is None:
                self._seed_from_disk(now.strftime("%Y%m%d"))
            version, attempt = self._version, self._attempt
            if self._busy:
                pass
            else:
                self._busy = True
                self._say("盘中贪恐V2 缓存已过期，转后台重算（本次最多等 %.1fs）" % budget)
                self._spawn(now)
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            time.sleep(0.05)
            with self._lock:
                if self._version != version:
                    return dict(self._result), True
                if self._attempt != attempt:
                    break               # 重算结束但没出新值：不必空等满预算
        with self._lock:
            if self._result is not None:
                return dict(self._result), False
        return None, False

    def peek(self, today: str = None):
        """只读缓存里已有的值（**不重算、不等待**）；不是指定日期或没有就返回 None。

        给「收盘后到当日收盘值算出来之前」的兜底用：那段时间只回放已经算过的当日值。
        """
        with self._lock:
            snap = self._result
        if isinstance(snap, dict) and (today is None or str(snap.get("date")) == str(today)):
            return dict(snap)
        return None

    def prewarm(self, now: datetime = None) -> bool:
        """非阻塞预热：缓存过期就起后台重算（推送前调用，让它与扫描并行跑）。"""
        now = now or datetime.now()
        if not intraday.in_session(now):
            return False
        with self._lock:
            if self._busy:
                return False
            if self._result is not None and (time.monotonic() - self._stamp) < self.ttl_s:
                return False
            self._busy = True
        self._say("盘中贪恐V2：后台预热（与推送扫描并行）")
        self._spawn(now)
        return True

    def _spawn(self, now):
        threading.Thread(target=self._compute, args=(now,),
                         name="emotion-intraday", daemon=True).start()

    def _compute(self, now):
        try:
            snap = self._service.intraday(now=now)
        except Exception as exc:
            snap = {"error": "%s: %s" % (type(exc).__name__, exc)}
        with self._lock:
            if isinstance(snap, dict) and not snap.get("error") and snap.get("intraday"):
                self._result = snap
                self._stamp = time.monotonic()
                self._version += 1
                self._say("盘中贪恐V2 已更新：%s %s（实时 %s）"
                          % (_fmt_score(snap.get("score")), snap.get("level") or "",
                             snap.get("quote_at") or ""))
            else:
                self._say("盘中贪恐V2 本次未出值（%s）"
                          % ((snap or {}).get("error") or "unknown"))
            self._busy = False
            self._attempt += 1


class EmotionService:
    """贪恐 V2 门面（详情见模块头）。"""

    def __init__(self, engine, provider=None, tdx_path: str = "", root=None, log=None,
                 quotes_fetcher=None):
        self.engine = engine
        self.provider = provider if provider is not None else getattr(engine, "provider", None)
        self.tdx_path = tdx_path or getattr(engine, "tdx_path", "") or ""
        self.root = root
        self.log = log or (lambda _m: None)
        self.quotes_fetcher = quotes_fetcher
        self.intraday_cache = IntradayCache(self, log=log)

    # ── 读（只读本地产物，UI 线程可用）──────────────────────────────────
    def close_snapshot(self):
        """最近一次「盘后口径」快照：先读 latest.json，没有再按序列现算。"""
        try:
            snap = self.engine.latest_cached()
        except Exception:
            snap = None
        if isinstance(snap, dict) and snap.get("score") is not None:
            return snap
        try:
            snap = self.engine.calculate()
        except Exception:
            snap = None
        if isinstance(snap, dict) and not snap.get("error") and snap.get("score") is not None:
            return snap
        return None

    def intraday_cached(self):
        """落盘的当日盘中快照（可能是别的进程/上一轮写的）。"""
        return store.load_intraday(self.root)

    def _today_intraday(self, now: datetime):
        """当日已算过的盘中快照（内存缓存 → 落盘）→ (snapshot|None, tag)。

        【为什么需要】15:00 收盘后到「当日收盘值」算出来（要先等日线落盘、再补算）之间
        有一段空档。没有它，中栏与推送会在这段时间显示**上一个交易日**的值，与用户口径
        「当日是指交易日当日」不符。这里只回放**已经算过的**当日值：不重算、不等待、
        不编造，标签里带上快照时刻。
        """
        today = now.strftime("%Y%m%d")
        snap = self.intraday_cache.peek(today)
        if snap is None:
            snap = self.intraday_cached()
        if isinstance(snap, dict) and snap.get("intraday") and str(snap.get("date")) == today:
            stamp = str(snap.get("quote_at") or "")
            return snap, ("盘中最后快照 %s" % stamp) if stamp else "盘中最后快照"
        return None, ""

    def display(self, now: datetime = None, wait_s: float = 0.0) -> dict:
        """中栏贪恐条要显示的当日值。优先级：盘中实时值 → 当日收盘值 → 当日最后盘中快照
        → 最近收盘值（标日期）。只读本地产物，不阻塞界面。
        """
        now = now or datetime.now()
        today = now.strftime("%Y%m%d")
        if intraday.in_session(now):
            snap, fresh = self.intraday_cache.get(wait_s=wait_s, now=now)
            if snap:
                stamp = str(snap.get("quote_at") or "")
                return {"snapshot": snap, "source": "intraday",
                        "tag": ("实时 %s" % stamp) if fresh else ("快照 %s" % stamp)}
        snap = self.close_snapshot()
        if snap is None or str(snap.get("date")) != today:
            # 当日收盘值还没出来：宁可回放当日的盘中快照，也别显示上一个交易日
            fallback, tag = self._today_intraday(now)
            if fallback:
                return {"snapshot": fallback, "source": "intraday", "tag": tag}
        if snap:
            return {"snapshot": snap, "source": "close", "tag": ""}
        return {"snapshot": None, "source": "none", "tag": ""}

    @staticmethod
    def bar_fields(snap: dict) -> dict:
        """快照 → 中栏贪恐条字段（与 V1 的 value/breadth/momentum/extreme 一一对应）。"""
        snap = snap or {}
        feats = snap.get("features") or {}
        meta = snap.get("meta") or {}
        return {
            "value": snap.get("score"),
            "label": snap.get("level") or "",
            "date": str(snap.get("date") or ""),
            "breadth": feats.get("breadth"),
            "momentum": feats.get("momentum"),
            # V1 的第三格是「极」（极端杀跌计数）；V2 用「量」（activity 分位）替代，
            # 标签文案在界面上跟着换（见 ui/main_window._on_fg_result）
            "extreme": feats.get("activity"),
            "trend": snap.get("trend") or "",
            "cycle": snap.get("cycle") or "",
            "confidence": snap.get("confidence"),
            "active": meta.get("active_count"),
            "intraday": bool(snap.get("intraday")),
            "unreliable": bool(meta.get("unreliable")),
        }

    # ── 算（必须后台线程）──────────────────────────────────────────────
    def latest_history_date(self) -> str:
        rows = store.load_series(self.root)
        return str(rows[-1].get("date")) if rows else ""

    def local_data_date(self) -> str:
        """本地日线最新交易日（用于判断盘后要不要补算）；取不到返回 ""。"""
        getter = getattr(self.provider, "get_latest_date", None)
        if not callable(getter):
            return ""
        try:
            return str(getter() or "")
        except Exception:
            return ""

    def needs_after_close(self) -> bool:
        """盘后是否需要补算：序列最新日期落后于本地日线最新日期。"""
        return bool(self.after_close_status().get("needed"))

    def after_close_status(self) -> dict:
        """盘后兜底判定一次取数：同时返回本地日线日期、序列日期、是否需要补算。

        只有 local_date == 当天 且 history_date 已追上 local_date，才算「当天补齐」；
        此时调用方可以当天不再重复扫描。本地日期还停在上一交易日时不能算补齐
        （否则今天的数据稍后下载完就不会再补算了）。
        """
        local = self.local_data_date()
        history = self.latest_history_date()
        return {
            "local_date": local,
            "history_date": history,
            "needed": bool(local) and history < local,
        }

    def ensure_history(self, *, force=False, progress_cb=None, heartbeat=None) -> dict:
        """盘后增量：全市场抽取 + 回放（幂等，重复调用不会重复写已有日期）。"""
        res = self.engine.build_history(force=force, progress_cb=progress_cb,
                                        heartbeat=heartbeat)
        return res or {}

    def intraday(self, now: datetime = None, save: bool = True) -> dict:
        """算当日盘中快照（必须后台线程：全市场读盘 + 实时行情约 10~15 秒）。"""
        return intraday.compute_intraday(
            self.engine, self.provider, self.tdx_path, now=now, root=self.root,
            log=self.log, quotes_fetcher=self.quotes_fetcher, save=save)

    # ── 文案（推送）─────────────────────────────────────────────────────
    def push_line(self, now: datetime = None, max_wait_s: float = None) -> str:
        """推送顶部的 V2 贪恐行；不出值返回 ""（调用方回退 V1 文案）。

        降级链（用户口径：盘中也要有当日值）：
          盘中：实时（带时限缓存） → 当日落盘快照 → 最近收盘值（标注"盘中实时暂不可用"）
          盘后：当日收盘值 → 当日最后盘中快照（标快照时刻） → 最近收盘值（标注具体日期）
        """
        now = now or datetime.now()
        today = now.strftime("%Y%m%d")
        snap, tag = None, ""
        if intraday.in_session(now):
            snap, fresh = self.intraday_cache.get(wait_s=max_wait_s, now=now)
            if snap:
                stamp = str(snap.get("quote_at") or "")
                tag = ("实时 %s" % stamp) if fresh else ("快照 %s" % stamp)
            else:
                snap = self.close_snapshot()
                tag = "盘中实时暂不可用"
        if snap is None:
            snap = self.close_snapshot()
        if snap is None or str(snap.get("date")) != today:
            # 当日值还没出来：有当日的盘中快照就用它（标时刻），避免推送在收盘后
            # 到日线落盘之间显示上一个交易日的值
            fallback, fallback_tag = self._today_intraday(now)
            if fallback:
                snap = fallback
                tag = ("%s；%s" % (tag, fallback_tag)) if tag else fallback_tag
        if snap is None:
            return ""
        text = format_push_line(snap, today, tag=tag)
        if not text:
            return ""
        try:
            block = format_recent_push_line(
                store.load_series(self.root),
                str(snap.get("date") or today), 3)
        except Exception:
            block = ""
        return text + ("\n" + block if block else "")
