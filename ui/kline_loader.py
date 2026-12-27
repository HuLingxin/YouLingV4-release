# -*- coding: utf-8 -*-
"""K线后台加载与实时合成，避免点击股票时在 UI 线程读盘/联网。"""
import time
from datetime import datetime

import pandas as pd
from PyQt5.QtCore import pyqtSignal

from ui.safe_worker import SafeWorker

# 实时合成/预取的统一时间窗口（交易日内）：集合竞价 09:15 ~ 收盘后 15:35。
# 15:05 之后数据源可能已切成静态快照，故必须配合 merge_realtime_row 的陈旧快照保护。
RT_MERGE_WINDOW = ("09:15", "15:35")

RT_OVERLAY_BATCH = 80      # 覆盖表每批请求只数（批量复用连接，几乎不增加耗时）
RT_OVERLAY_LIMIT = 500     # 覆盖表容量上限（只）
RT_OVERLAY_TTL = 90.0      # 覆盖表单行有效期（秒）


def realtime_row(quote: dict, today: str):
    """实时快照 → 当日 K 线行；无有效价格时返回 None。

    单位口径：实时 vol 为「股」，日线 vol 为「手」，统一换算成手再合成。
    """
    price = float(quote.get("price") or 0)
    if price <= 0:
        return None
    return {
        "date": today,
        "open": float(quote.get("open") or price),
        "high": float(quote.get("high") or price),
        "low": float(quote.get("low") or price),
        "close": price,
        "vol": float(quote.get("vol") or 0) / 100.0,
        "amount": float(quote.get("amount") or 0),
    }


def merge_realtime_row(df, row):
    """把当日 K 线行合并进本地日线：本地末根已是当日则原位更新，否则追加。

    陈旧快照保护：本地末根非今日，而实时行情与本地末根几乎一致，说明数据源
    尚未切到今日（返回上一交易日静态快照），此时不追加，避免末根被复制一份。
    """
    if df is None or len(df) == 0:
        return pd.DataFrame([row])
    df2 = df.copy()
    today = str(row.get("date") or "")
    last = str(df2["date"].iloc[-1])
    if today and last[-8:] == today:
        for k, v in row.items():
            df2.loc[df2.index[-1], k] = v
        return df2
    lc = float(df2["close"].iloc[-1])
    lv = float(df2["vol"].iloc[-1])
    if (abs(float(row["close"]) - lc) < 1e-9
            and abs(float(row["vol"]) - lv) <= max(1e-6, abs(lv) * 1e-6)):
        return df2
    return pd.concat([df2, pd.DataFrame([row])], ignore_index=True)


def merge_today_realtime(provider, code: str, df, adj: str, force: bool = False, now=None):
    """盘中把实时行情合成当日 K 线追加/更新（qfq/none 口径）。

    仅交易时段才合成：非交易时段数据源返回的是上一交易日静态快照，
    直接追加会造成“最后一根 K 线被复制一份”并带出异常成交量柱。
    """
    try:
        if adj == "hfq":
            return df
        sup = getattr(provider, "supports_realtime", None)
        if sup is None or not sup():
            return df
        from domain.calendar import is_trade_day
        if now is None:
            now = datetime.now()
        if not is_trade_day(now):
            return df
        hm = now.strftime("%H:%M")
        if not (RT_MERGE_WINDOW[0] <= hm <= RT_MERGE_WINDOW[1]):
            return df
        today = now.strftime("%Y%m%d")
        quotes = provider.get_realtime_quotes([code], force=force)
        q = quotes.get(code)
        if not q:
            return df
        row = realtime_row(q, today)
        if row is None:
            return df
        return merge_realtime_row(df, row)
    except Exception:
        return df


class KLineLoadWorker(SafeWorker):
    """后台加载单只股票本地日线，先尽快回传渲染。

    seq 用于“最新请求优先”：连续点击时旧请求的结果会被主窗口丢弃。
    """

    sig_loaded = pyqtSignal(int, str, str, object, object)  # seq, code, name, sig, df
    sig_load_error = pyqtSignal(int, str, str)              # seq, code, error

    def __init__(self, provider, seq, code, name, sig, adj, parent=None, rt_row=None,
                 max_bars=None):
        super().__init__(parent)
        self._provider = provider
        self._seq = seq
        self._code = code
        self._name = name
        self._sig = sig
        self._adj = adj
        self._max_bars = max_bars          # None=默认800；<=0=读全量（「显示全部」）
        self._rt_row = rt_row          # 覆盖表命中时，本地日线读完后直接合并当日行
        self.rt_row_applied = False    # 供主窗口判断是否还要再走一次实时补充

    def _run(self):
        try:
            max_bars = self._max_bars if self._max_bars is not None else 800
            df = self._provider.get_kline(self._code, max_bars, adjust=self._adj)
            if self._rt_row is not None:
                try:
                    df = merge_realtime_row(df, self._rt_row)
                    self.rt_row_applied = True
                except Exception:
                    self.rt_row_applied = False
            self.sig_loaded.emit(self._seq, self._code, self._name, self._sig, df)
        except Exception as exc:
            self.sig_load_error.emit(self._seq, self._code, str(exc))


class KLineRealtimeWorker(SafeWorker):
    """后台补充当日实时行情，不阻塞本地日线的首次渲染。"""

    sig_loaded = pyqtSignal(int, str, str, object, object)

    def __init__(self, provider, seq, code, name, sig, adj, local_df, parent=None):
        super().__init__(parent)
        self._provider = provider
        self._seq = seq
        self._code = code
        self._name = name
        self._sig = sig
        self._adj = adj
        self._local_df = local_df

    def _run(self):
        try:
            df = merge_today_realtime(self._provider, self._code,
                                      self._local_df, self._adj)
            self.sig_loaded.emit(self._seq, self._code, self._name, self._sig, df)
        except Exception:
            self.sig_loaded.emit(self._seq, self._code, self._name,
                                 self._sig, self._local_df)


class RealtimeOverlay:
    """「当日 K 线」内存覆盖表：盘中预取，点股时首帧即含当日那根。

    只在交易时段收集 date == 今天的行；跨日 / 超 TTL / 维护完成即失效。
    始终只驻内存，绝不落盘（不写 .day、xdxr 或任何缓存文件）。
    """

    def __init__(self, limit: int = RT_OVERLAY_LIMIT, ttl: float = RT_OVERLAY_TTL):
        self._limit = int(limit)
        self._ttl = float(ttl)
        self._rows = {}      # code -> (写入时间戳, 交易日, 当日 K 线行)
        self._day = ""       # 覆盖表所属交易日 YYYYMMDD

    def _rollover(self, today: str):
        if self._day != today:
            self._rows.clear()
            self._day = today

    def put_many(self, quotes: dict, today: str, ts: float = None) -> int:
        """批量写入实时快照；返回实际写入条数（越界的新 code 直接丢弃）。"""
        if ts is None:
            ts = time.time()
        self._rollover(today)
        added = 0
        for code, q in (quotes or {}).items():
            try:
                row = realtime_row(q, today)
            except Exception:
                continue
            if row is None:
                continue
            if code not in self._rows and len(self._rows) >= self._limit:
                continue
            self._rows[code] = (ts, today, row)
            added += 1
        return added

    def get(self, code: str, today: str = None, ts: float = None):
        """取某只股票的当日行；跨日或已过期返回 None。"""
        if ts is None:
            ts = time.time()
        if today is None:
            today = datetime.now().strftime("%Y%m%d")
        self._rollover(today)
        item = self._rows.get(code)
        if not item:
            return None
        ts0, day, row = item
        if day != today or (ts - ts0) > self._ttl:
            return None
        return row

    def clear(self):
        self._rows.clear()
        self._day = ""

    def __len__(self):
        return len(self._rows)


class OverlayFetchWorker(SafeWorker):
    """批量预取「当日 K 线」到覆盖表：后台线程，按 RT_OVERLAY_BATCH 分批。"""

    def __init__(self, provider, overlay, codes, parent=None):
        super().__init__(parent)
        self._provider = provider
        self._overlay = overlay
        self._codes = list(codes or [])

    def _run(self):
        try:
            from domain.calendar import is_trade_day
            now = datetime.now()
            if not is_trade_day(now):
                return
            hm = now.strftime("%H:%M")
            if not (RT_MERGE_WINDOW[0] <= hm <= RT_MERGE_WINDOW[1]):
                return
            today = now.strftime("%Y%m%d")
            codes = self._codes[:RT_OVERLAY_LIMIT]
            for i in range(0, len(codes), RT_OVERLAY_BATCH):
                batch = codes[i:i + RT_OVERLAY_BATCH]
                try:
                    quotes = self._provider.get_realtime_quotes(batch, force=True)
                except Exception:
                    continue
                self._overlay.put_many(quotes, today)
        except Exception:
            pass
