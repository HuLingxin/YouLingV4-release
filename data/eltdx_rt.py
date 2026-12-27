# -*- coding: utf-8 -*-
"""eltdx 实时快照客户端（MAC 协议），作为 pytdx/mootdx 报价失效时的兜底。"""
import time
from typing import Dict, List, Optional, Tuple


class EltdxRealtime:
    """惰性单客户端实时行情。

    返回结构与 PyTdxProvider.get_realtime_quotes 一致：
    {code: {open, high, low, price, prev_close, vol(股), amount(元)}}
    """

    CHUNK_SIZE = 200        # 单次 get_snapshots 的代码上限（分块拉取）
    MAX_ROUNDS = 3          # 初拉 + 缺失补拉的最多轮数

    def __init__(self, hosts: Optional[List[str]] = None, timeout: float = 6.0):
        self._hosts = list(hosts or [])
        self._timeout = timeout
        self._client = None
        self._fail_until = 0.0

    def _default_hosts(self) -> List[str]:
        try:
            from engine.tdx_server_pool import get_pool
            pool = get_pool()
            pool.ensure_ready()
            cands = pool.get_candidates(preferred_first=True)[:30]
            return [f"{ip}:{port}" for ip, port in cands if ip and port]
        except Exception:
            return ["117.34.114.20:7709", "180.153.18.170:7709"]

    def _ensure(self) -> bool:
        if self._client is not None:
            return True
        try:
            from eltdx import TdxClient
        except ImportError:
            return False
        try:
            hosts = self._hosts or self._default_hosts()
            self._client = TdxClient.from_hosts(hosts, timeout=self._timeout,
                                                probe_hosts=True)
            return True
        except Exception:
            self._client = None
            return False

    @staticmethod
    def _prefix(code: str) -> str:
        return ("sh" if code.startswith(("6", "9")) else "sz") + code

    @staticmethod
    def _map_snapshot(s) -> Tuple[str, dict]:
        """把一条快照映射成 (code, rec)；无效/无价快照返回 ("", {})。"""
        code = str(getattr(s, "code", "") or "")
        if len(code) != 6:
            return "", {}
        price = float(getattr(s, "last_price", 0) or 0)
        if price <= 0:
            return "", {}
        return code, {
            "open": float(getattr(s, "open_price", 0) or 0),
            "high": float(getattr(s, "high_price", 0) or 0),
            "low": float(getattr(s, "low_price", 0) or 0),
            "price": price,
            "prev_close": float(getattr(s, "pre_close_price", 0) or 0),
            "vol": float(getattr(s, "total_hand", 0) or 0) * 100,
            "amount": float(getattr(s, "amount", 0) or 0),
        }

    def _fetch_chunked(self, codes: List[str]) -> Dict[str, dict]:
        """按块拉取快照并合并；单块异常只跳过该块，不影响其它块。"""
        out: Dict[str, dict] = {}
        for i in range(0, len(codes), self.CHUNK_SIZE):
            batch = codes[i:i + self.CHUNK_SIZE]
            try:
                snaps = self._client.quotes.get_snapshots(
                    [self._prefix(c) for c in batch])
            except Exception:
                continue
            for s in snaps or []:
                code, rec = self._map_snapshot(s)
                if code:
                    out[code] = rec
        return out

    def quotes(self, codes: List[str]) -> Dict[str, dict]:
        if not codes:
            return {}
        if time.time() < self._fail_until:
            return {}
        if not self._ensure():
            self._fail_until = time.time() + 60
            return {}
        codes = list(dict.fromkeys(codes))  # 去重、保序
        out: Dict[str, dict] = {}
        remaining = codes
        for _ in range(self.MAX_ROUNDS):
            if not remaining:
                break
            added = 0
            for code, rec in self._fetch_chunked(remaining).items():
                if code not in out:
                    out[code] = rec
                    added += 1
            if added == 0:
                break  # 本轮无新增，停止补拉（剩下的多为停牌/无行情）
            remaining = [c for c in codes if c not in out]
        if not out:
            self._fail_until = time.time() + 60
        return out

    def fetch(self, codes: List[str]) -> Tuple[dict, dict]:
        """RealtimeChain 源契约：(quotes, meta)。"""
        q = self.quotes(codes)
        if q:
            return q, {"snapshot_time": time.strftime("%Y%m%d %H:%M:%S"),
                       "server": "eltdx"}
        return {}, {}

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._client = None
