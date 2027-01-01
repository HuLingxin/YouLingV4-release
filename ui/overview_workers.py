# -*- coding: utf-8 -*-
"""概述概念后台 worker（从 main_window 拆出的独立功能块）。"""
from datetime import datetime

from PyQt5.QtCore import pyqtSignal

from ui.safe_worker import SafeWorker


class _OverviewClosedDayWorker(SafeWorker):
    """补「最近一个已收盘交易日」的概念定稿：官方板块指数快照，2 个请求 ~1.5 秒。

    盘前/非交易日点「刷新」时用：此时 snapshot 会拿到上一交易日的收盘值，
    直接写 intraday.json 会贴错日期，所以改为把它正确写进 days/{该交易日}.json。
    """

    sig_done = pyqtSignal(object)

    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self._svc = svc

    def _run(self):
        from engine.concept import compute as ccompute
        from engine.concept import store as cstore
        from engine.concept.service import latest_closed_day
        day = latest_closed_day(datetime.now())
        if not day:
            self.sig_done.emit({"skipped": "no_closed_day"})
            return
        pct = self._svc.official_index_pct()
        if not pct:
            self.sig_done.emit({"error": "官方板块指数取不到（检查 Key / 网络）"})
            return
        rows = ccompute.build_rows([b.to_dict() for b in self._svc.registry], {}, pct)
        cstore.save_day(day, rows, source="fuyao-index",
                        root=getattr(self._svc, "_root", None))
        n = sum(1 for r in rows if r.get("pct") is not None)
        self.sig_done.emit({"day": day, "boards": n})


class _OverviewConceptMembersWorker(SafeWorker):
    """点 Top5 概念 → 后台取该板块的成分股名单 + 每只成分股的当日涨跌幅。"""

    sig_done = pyqtSignal(object)

    def __init__(self, svc, name, name_map=None, parent=None):
        super().__init__(parent)
        self._svc = svc
        self._name = str(name or "")
        self._name_map = dict(name_map or {})

    def _run(self):
        try:
            from engine.concept import compute as cp
            reg = self._svc.registry
            board = (reg.by_name() or {}).get(self._name)
            if board is None:
                self.sig_done.emit({"name": self._name, "error": "板块目录里没有这个板块"})
                return
            # 成分股优先现取同花顺官方最新名单（一次请求 ~0.2 秒）；无 Key/失败用目录里的
            members, src = [], ""
            client = getattr(self._svc, "client", None)
            if client is not None:
                try:
                    members = list(client.constituents(board.thscode) or [])
                    if members:
                        src = "fuyao"
                except Exception:
                    members = []
            if not members:
                members = list(board.members or [])
                src = "catalog" if members else ""
            if not members:
                self.sig_done.emit({"name": self._name, "error": "该板块没有成分股数据"})
                return
            pct, psrc, _skip = self._svc.pct_for_codes(members)
            rows = []
            for m in members:
                code = cp.norm_code(m)
                if not code:
                    continue
                rows.append({"code": code,
                             "name": str(self._name_map.get(code) or ""),
                             "pct": pct.get(code)})
            # 有涨跌幅的排前（降序）；取不到涨跌幅的不丢，排最后
            rows.sort(key=lambda r: (r.get("pct") is None, -(r.get("pct") or 0.0)))
            self.sig_done.emit({"name": self._name, "rows": rows,
                                "total": len(rows), "source": psrc,
                                "member_source": src})
        except Exception as e:
            self.sig_done.emit({"name": self._name, "error": str(e)})


