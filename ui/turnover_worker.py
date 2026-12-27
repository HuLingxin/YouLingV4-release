# -*- coding: utf-8 -*-
"""成交排行后台 Worker：本地日线滚动窗口聚合（+ 日榜盘中实时），产出个股榜/行业榜。"""
from datetime import datetime

from PyQt5.QtCore import pyqtSignal

from engine.turnover_ranking import (
    sessions_up_to,
    window_base_date,
    window_metrics,
    rank_rows,
    build_industry_summary,
    rank_industry_rows,
    is_trading_session,
)
from ui.safe_worker import SafeWorker


def _bar_count(n_sessions: int) -> int:
    """按窗口大小读取适量日线尾部，控制 IO。"""
    if n_sessions <= 1:
        return 12
    if n_sessions <= 5:
        return 30
    if n_sessions <= 20:
        return 60
    return 300


class TurnoverWorker(SafeWorker):
    sig_result = pyqtSignal(dict)

    def __init__(self, local, source, industry, period: str = "day",
                 cutoff: str = "", top_n: int = 10, parent=None):
        super().__init__(parent)
        self._local = local
        self._source = source
        self._industry = industry
        self._period = period
        self._cutoff = cutoff or datetime.now().strftime("%Y%m%d")
        self._top_n = top_n

    def _run(self):
        from engine.turnover_ranking import PERIOD_SESSIONS
        n = PERIOD_SESSIONS.get(self._period, 1)
        today = datetime.now().strftime("%Y%m%d")

        stock_list = self._local.get_stock_list() or []
        codes = [c for c, _path in stock_list]
        if not codes:
            raise RuntimeError("未找到本地股票列表（请先维护/下载日线数据）")
        name_map = self._local.get_stock_name_map() or {}

        # 行业缓存过期且 QMT 可达时刷新一次（内部失败不影响个股榜）
        industry_ok = not self._industry.is_empty()
        if self._industry.is_stale():
            try:
                if self._industry.refresh():
                    industry_ok = True
            except Exception:
                pass
        # 主缓存不覆盖次新股（QMT 的申万成分偏旧）→ 用通达信 F10 兜底补一次；
        # 已补过的当天直接跳过，之后每天只多出当天新上市的那几只
        if industry_ok:
            try:
                self._industry.topup_missing(codes)
            except Exception:
                pass

        # 日榜 + 交易时段 + 截止日=今天 → 盘中实时；否则/失败 → 日线快照
        want_live = (n == 1 and is_trading_session()
                     and self._cutoff == today)
        live = False
        rt = {}
        if want_live:
            rt = self._source.realtime(codes, force=True)
            live = bool(rt)

        local_latest = self._local.get_latest_date()
        if not live and local_latest:
            cutoff = local_latest if local_latest < self._cutoff else self._cutoff
        else:
            cutoff = self._cutoff

        dates = sessions_up_to(cutoff, n)
        if not dates:
            raise RuntimeError("截止日附近无交易日历数据")
        last_date = dates[-1]
        base_date = window_base_date(dates)

        rows = []
        bar_n = _bar_count(n)
        for code in codes:
            bars = self._local.get_kline(code, bar_n)
            rt_code = rt.get(code) or {} if (live and n == 1) else None
            m = window_metrics(code, name_map.get(code, code) or code,
                               bars, dates, base_date, rt_code)
            if m is not None:
                rows.append(m)

        industry_of = {}
        for code in codes:
            ind = self._industry.industry_of(code)
            if ind:
                industry_of[code] = ind
        for r in rows:
            r["industry"] = industry_of.get(r.get("code"), "") or ""

        market = rank_rows(rows, top_n=self._top_n)
        ind_top = rank_industry_rows(
            build_industry_summary(rows, industry_of), top_n=self._top_n)

        industry_stocks = {}
        for s in ind_top:
            ind_rows = [r for r in rows if r.get("industry") == s["industry"]]
            if ind_rows:
                industry_stocks[s["industry"]] = rank_rows(
                    ind_rows, top_n=self._top_n)

        if live:
            src_name = "QMT" if self._source.mode() == "qmt" else "Mootdx"
        else:
            src_name = f"日线 {last_date[4:6]}-{last_date[6:8]}"
        self.sig_result.emit({
            "market": market,
            "industries": ind_top,
            "industry_stocks": industry_stocks,
            "industry_ok": industry_ok or bool(ind_top),
            "source": src_name,
            "live": live,
            "period": self._period,
            "cutoff": last_date,
            "updated": datetime.now().strftime("%H:%M:%S"),
            "stock_count": len(rows),
        })
