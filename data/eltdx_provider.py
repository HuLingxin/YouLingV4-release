# -*- coding: utf-8 -*-
"""eltdx 数据源（MAC 协议通道）。

本地 vipdoc 读取由内部 TdxProvider 承载；在线 K 线、分钟线、实时报价走 eltdx。
名称表仍复用 pytdx 的证券列表通道（证券数量/列表命令未受屏蔽影响）。
"""
import time
from typing import Optional

import pandas as pd

from .provider import DataProvider, normalize_minute_bars
from .tdx_provider import TdxProvider
from .name_fetch import cached_stock_name_map


class EltdxProvider(DataProvider):
    """eltdx 网络数据源：本地文件读 + eltdx MAC 协议在线行情。"""

    _AS_PREFIXES = ("60", "68", "00", "30")
    _UNIVERSE_MIN_CODES = 3000
    _UNIVERSE_TTL_S = 1800
    _MINUTE_PERIODS = {1: "1m", 5: "5m", 15: "15m", 30: "30m", 60: "60m"}

    def __init__(self, tdx_path: str = ""):
        self._tdx_path = str(tdx_path or "")
        self._local = TdxProvider(tdx_path) if tdx_path else None
        self._rt = None
        self._rt_cache = {}
        self._rt_cache_time = 0.0
        self._last_rt_meta = {}
        self._online_universe = None
        self._online_universe_ts = 0.0
        self._online_universe_day = ""

    # ── 连接 ──
    def _default_hosts(self) -> list:
        try:
            from engine.tdx_server_pool import get_pool
            pool = get_pool()
            pool.ensure_ready()
            cands = pool.get_candidates(preferred_first=True)[:30]
            return [f"{ip}:{port}" for ip, port in cands if ip and port]
        except Exception:
            return ["117.34.114.20:7709"]

    def _client(self):
        from eltdx import TdxClient
        return TdxClient.from_hosts(self._default_hosts(), timeout=6, probe_hosts=True)

    @staticmethod
    def _market(code: str) -> str:
        return "sh" if code.startswith(("6", "9")) else "sz"

    def _eltdx_rt(self):
        if self._rt is None:
            from .eltdx_rt import EltdxRealtime
            self._rt = EltdxRealtime()
        return self._rt

    # ── 历史 K 线（本地优先） ──
    def get_kline(self, code: str, max_bars: int = 800, adjust: str = "none"):
        if self._local:
            df = self._local.get_kline(code, max_bars, adjust=adjust)
            if df is not None and len(df) > 0:
                return df
        return None

    def get_minute_kline(self, code: str, period: int = 1, count: int = 240,
                         date_str: str = "") -> Optional[pd.DataFrame]:
        import os
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return None
        p = self._MINUTE_PERIODS.get(int(period))
        if p is None:
            return None
        try:
            c = self._client()
        except Exception:
            return None
        try:
            series = c.bars.get(f"{self._market(code)}{code}", period=p, count=count)
        except Exception:
            return None
        finally:
            try:
                c.close()
            except Exception:
                pass
        rows = []
        for b in getattr(series, "bars", None) or []:
            rows.append({
                "datetime": b.time,
                "open": float(b.open), "high": float(b.high),
                "low": float(b.low), "close": float(b.close),
                "amount": float(getattr(b, "amount", 0.0) or 0.0),
                "volume": int(round(float(getattr(b, "volume_lots", 0.0) or 0.0))),
            })
        if not rows:
            return None
        out = normalize_minute_bars(pd.DataFrame(rows))
        if out is None or not date_str:
            return out
        out = out[out["datetime"].dt.strftime("%Y%m%d") == str(date_str)]
        return out.reset_index(drop=True) if len(out) else None

    # ── 股票池 ──
    def get_stock_list(self, prefixes=None):
        if prefixes is None:
            prefixes = list(self._AS_PREFIXES)
        local = self._local.get_stock_list(prefixes) if self._local else []
        if len(local) >= self._UNIVERSE_MIN_CODES:
            return local
        codes = self._online_universe_codes()
        if codes:
            return [(c, "") for c in codes if any(c.startswith(p) for p in prefixes)]
        return local

    def _online_universe_codes(self) -> list:
        day = time.strftime("%Y%m%d")
        if (self._online_universe and self._online_universe_day == day
                and time.time() - self._online_universe_ts < self._UNIVERSE_TTL_S):
            return self._online_universe
        try:
            codes = self._fetch_universe_codes()
        except Exception:
            codes = []
        if len(codes) >= self._UNIVERSE_MIN_CODES:
            self._online_universe = codes
            self._online_universe_ts = time.time()
            self._online_universe_day = day
            return codes
        return self._online_universe or codes

    def _fetch_universe_codes(self) -> list:
        import os
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return []
        try:
            c = self._client()
        except Exception:
            return []
        try:
            raw = c.codes.all_a_shares() or []
        finally:
            try:
                c.close()
            except Exception:
                pass
        out = []
        for s in raw:
            s = str(s).strip().lower()
            code = s[2:] if s[:2] in ("sh", "sz") else s
            if code.isdigit() and len(code) == 6:
                out.append(code)
        return out

    # ── 名称 ──
    def get_stock_name_map(self) -> dict:
        return cached_stock_name_map(self)

    def supports_name_online(self) -> bool:
        return True

    def fetch_online_name_map(self) -> dict:
        import os
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return {}
        try:
            from .pytdx_provider import PyTdxProvider
            return PyTdxProvider(self._tdx_path).fetch_online_name_map() or {}
        except Exception:
            return {}

    # ── 实时行情 ──
    def supports_realtime(self) -> bool:
        return True

    def get_realtime_quotes(self, codes: list, force: bool = False) -> dict:
        import os
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return {}
        if self._rt_cooldown_active():
            return {}
        now = time.time()
        if (not force and self._rt_cache and now - self._rt_cache_time < 60
                and all(c in self._rt_cache for c in codes)):
            return self._rt_cache
        if not codes:
            return {}
        try:
            out = self._eltdx_rt().quotes(codes)
        except Exception:
            out = {}
        if not out:
            self._mark_rt_failed()
            return {}
        self._rt_cache = out
        self._rt_cache_time = now
        self._last_rt_meta = {"snapshot_time": "", "server": "eltdx"}
        return out

    # ── 其它 ──
    def get_latest_date(self) -> str:
        if self._local:
            return self._local.get_latest_date()
        return ""

    def invalidate_caches(self):
        if self._local:
            self._local.invalidate_caches()
        self._online_universe = None
        self._online_universe_ts = 0.0
        self._online_universe_day = ""
