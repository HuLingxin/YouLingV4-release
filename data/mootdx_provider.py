# -*- coding: utf-8 -*-
import sys
import threading
import time
from typing import Optional

import pandas as pd
from .provider import DataProvider, normalize_minute_bars
from .realtime_chain import RealtimeChain, parse_snapshot_time
from .tdx_provider import TdxProvider
from .name_fetch import cached_stock_name_map, fetch_full_security_list


class MootdxProvider(DataProvider):
    """mootdx 网络数据源。实时行情通过 mootdx 获取，历史K线复用本地 TDX。

    实时行情：显式绑定 engine.tdx_server_pool 的可用机（不再听凭 mootdx 持久化的
    BESTIP），失败按候选顺序换机，并叠加 pytdx 直连兜底。原因见
    data/realtime_chain.py 的模块说明（僵尸机静默返回空 = 误报「确无命中」）。
    """

    RT_BATCH = 80                 # 单次行情请求上限（pytdx/tdx 协议）
    RT_CACHE_TTL_S = 30           # 成功结果缓存（同一轮 L2/L3 复用）
    RT_FETCH_BUDGET_S = 12.0      # 单次抓取的批间截止：僵尸机单请求可能卡几十秒
    RT_FAIL_STREAK = 3            # 连续批次异常阈值：达阈值才判定客户端失效
    RT_SOURCE_BUDGET_S = 15.0     # 兜底链给 mootdx 源的硬预算
    CLIENT_CONNECT_TIMEOUT_S = 3.0
    CLIENT_REBUILD_BUDGET_S = 12.0
    CLIENT_BAD_S = 60             # 「连不上」冷却
    CLIENT_EMPTY_S = 30           # 「连得上但不供数」冷却（僵尸机：换机）
    MAX_CLIENT_TRIES = 3          # 单次重建最多试几台候选机
    PROBE_CODE = "600000"         # 客户端可用性探针：要真取到数据，TCP 通不算数
    FALLBACK_FAIL_S = 60          # 兜底源失败冷却
    # 单位口径（勿改错）：TDX 原始报价 vol 单位是「手」，与本地 .day 同口径；
    # 而 _stitch_realtime()/merge_today_realtime() 按「实时 vol 单位为股」再除 100。
    # 所以这里必须 ×100 返回，两边相抵后与 .day 序列同口径。三个 provider 必须一致，
    # 否则同一次扫描换个数据源就会得出不同的量比/放量结论。
    RT_VOL_TO_SHARES = 100

    def __init__(self, tdx_path: str):
        self._local = TdxProvider(tdx_path)
        self._tdx_path = str(tdx_path or "")
        self._client = None           # 复用 mootdx 客户端, 避免每次调用重建连接
        self._client_key = None       # 当前客户端绑定的 (ip, port)
        self._client_ok = False
        self._client_reported = False
        self._client_bad_until = 0.0      # 连接失败冷却截止时间
        self._client_empty_until = 0.0    # 连得上但不供数（僵尸机）的冷却截止时间
        self._empty_streak = 0
        self._fallbacks = {}              # kind -> provider（惰性构建）
        self._fallback_fail_until = {}    # kind -> 冷却截止
        self._last_rt_meta = {}
        self._last_rt_report = {}
        self._lock = threading.Lock()     # 仅护客户端重建，不护网络 I/O（避免 UI 线程被拖住）
        # 护「这条共享 socket 上不并发收发」：客户端跨线程复用（复用是性能前提，构造即建连），
        # 而 mootdx 底层 tdxpy 的 TdxHq_API 默认不带命令级锁，多线程并发 quotes()/bars()
        # 会在同一条 socket 上串包。可重入，便于串行壳包住整段取数。
        self._client_lock = threading.RLock()
        # 源用 lambda 包一层：链在调用时才查找方法（便于替换/测试，也让来源可动态调整）
        self._chain = RealtimeChain(
            [("eltdx", lambda codes: self._fetch_eltdx(codes)),
             ("mootdx", lambda codes: self._fetch_mootdx(codes)),
             ("pytdx", lambda codes: self._fetch_pytdx(codes))],
            cache_ttl_s=self.RT_CACHE_TTL_S,
            source_budget_s=self.RT_SOURCE_BUDGET_S,
            log=self._rt_log)

    # ---- 历史K线：委托给本地 TDX ----
    def get_kline(self, code: str, max_bars: int = 800, adjust: str = "none"):
        return self._local.get_kline(code, max_bars, adjust=adjust)

    def factor_download_failures(self) -> int:
        return self._local.factor_download_failures()

    def get_stock_list(self, prefixes=None):
        return self._local.get_stock_list(prefixes)

    def get_stock_name_map(self):
        """获取股票代码→名称映射（只读本地/内存缓存，绝不触网）。

        联网刷新由 refresh_stock_names() 在扫描/下载/后台任务里显式调用，
        避免主线程（自选列表、搜索框等界面路径）被网络请求拖卡。
        """
        return cached_stock_name_map(self)

    def supports_name_online(self) -> bool:
        """可通过 mootdx 在线交易所刷新名称表。"""
        return True

    def fetch_online_name_map(self) -> dict:
        """在线名称表（串行壳，见 _client_lock）。"""
        with self._client_lock:
            return self._fetch_online_name_map_serial()

    def _fetch_online_name_map_serial(self) -> dict:
        """通过底层 pytdx 分页拉取最新 代码→名称（沪深全量分页）。

        不使用 mootdx client.stocks()：其内部 tqdm 进度条在
        GUI 进程里会与 tqdm 监控线程互锁（曾导致扫描
        线程无限卡死）。
        """
        client = self._get_client()
        if client is None:
            return {}
        api = getattr(client, "client", None)
        if api is None:
            return {}
        try:
            merged = fetch_full_security_list(api)
            return merged if len(merged) >= 500 else {}
        except Exception:
            self._mark_client_bad()
            return {}

    def get_latest_date(self):
        return self._local.get_latest_date()

    def invalidate_caches(self):
        self._local.invalidate_caches()
        try:
            self._chain.invalidate()   # 实时行情缓存随数据源切换一起失效
        except Exception:
            pass

    def has_date(self, date_str: str, sample: int = 50) -> tuple:
        """校验本地数据是否已覆盖目标交易日(委托本地 TDX)。"""
        return self._local.has_date(date_str, sample)

    # ---- 实时行情：mootdx（显式绑定服务器池 + 多源兜底） ----
    def _get_client(self, deadline: float = None):
        """获取可复用的 mootdx 客户端，显式绑定服务器池里的可用机。

        为什么必须显式绑定：`Quotes.factory()` 不指定 server 时用的是 mootdx 持久化的
        BESTIP（~/.mootdx/config.json）。公开服务器里的「僵尸机」一旦被写进去，
        quotes() 会一直返回空且不抛异常（本机实测 BESTIP=115.238.56.198 就是这种）。
        auto_retry=False：僵尸机在 tdxpy 内部会重试几十秒（实测单次 43s），关掉后
        ~5s 超时即返回，才来得及换机。探针必须真的取到一行行情：tdxpy 的 connect()
        失败只返回 False 不抛异常，「TCP 通」不能当作可用。
        """
        now = time.time()
        if self._client is not None and self._client_ok:
            return self._client
        if now < self._client_bad_until or now < self._client_empty_until:
            return None
        if deadline is None:
            deadline = time.monotonic() + self.CLIENT_REBUILD_BUDGET_S
        try:
            from mootdx.quotes import Quotes
        except Exception:
            self._mark_client_bad()
            return None
        if not self._lock.acquire(blocking=False):
            return None       # 已有线程在重建客户端，本次不重复建（交给其它源或下次）
        try:
            for ip, port in self._server_candidates():
                if time.monotonic() >= deadline:
                    break
                client = None
                try:
                    client = Quotes.factory(market="std",
                                            timeout=self.CLIENT_CONNECT_TIMEOUT_S,
                                            server=(ip, port), auto_retry=False)
                    probe = client.quotes(symbol=[self.PROBE_CODE])
                except Exception:
                    self._close_client(client)
                    self._pool_note(ip, port, failed=True)
                    continue
                if probe is None or len(probe) == 0:
                    self._close_client(client)     # 连得上但不供数：僵尸机
                    self._pool_note(ip, port, empty=True)
                    continue
                self._client, self._client_key = client, (ip, port)
                self._client_ok = True
                self._client_reported = False
                self._empty_streak = 0
                return client
            self._mark_client_bad()
            return None
        finally:
            self._lock.release()

    def _server_candidates(self) -> list:
        """服务器池候选机（实测供数的排前）；池不可用时退回内置默认机。"""
        try:
            from engine.tdx_server_pool import get_pool
            cands = get_pool().get_candidates()
            if cands:
                return cands[:self.MAX_CLIENT_TRIES]
        except Exception:
            pass
        return [("180.153.18.170", 7709)]

    def _close_client(self, client=None):
        """释放客户端连接（mootdx 的 close 在断链时会抛错，这里吞掉）。"""
        client = self._client if client is None else client
        if client is self._client:
            self._client, self._client_key = None, None
        self._client_ok = False
        try:
            if client is not None:
                client.close()
        except Exception:
            pass

    @staticmethod
    def _pool_note(ip, port, failed: bool = False, empty: bool = False, ok: bool = False):
        """把连接结果回写服务器池：供数验证/失败冷却跨调用累积，下次自动换机。"""
        try:
            from engine.tdx_server_pool import get_pool
            pool = get_pool()
            if failed:
                pool.mark_failed(ip, port)
            elif empty:
                pool.note_empty(ip, port)
            elif ok:
                pool.mark_success(ip, port, "mootdx-rt")
        except Exception:
            pass

    def _mark_client_bad(self, reason: str = "connect"):
        """冷却当前客户端：连不上用 BAD 冷却，连得上不供数用 EMPTY 冷却。"""
        self._close_client()
        now = time.time()
        if reason == "empty":
            self._empty_streak += 1
            self._client_empty_until = now + self.CLIENT_EMPTY_S
        else:
            self._empty_streak = 0
            self._client_bad_until = now + self.CLIENT_BAD_S

    @staticmethod
    def _rt_log(msg: str):
        """兜底链降级日志：只在真的换源/失败时打印，正常路径保持安静。"""
        print(msg, file=sys.stderr)

    def get_realtime_quotes(self, codes: list, force: bool = False) -> dict:
        """取实时行情（mootdx 绑定机 → pytdx 直连 兜底）。

        全部源失败返回 {}（绝不用旧快照冒充当前行情）；尝试轨迹写进
        last_realtime_report()，调度据此「不推 + 顺延补推」并说明原因。
        """
        if not codes:
            return {}
        quotes = self._chain.get_quotes(codes, force=force)
        report = dict(self._chain.report or {})
        self._last_rt_report = report
        self._last_rt_meta = dict(report.get("meta") or {}) if quotes else {}
        return quotes

    # ---- 兜底源（惰性构建：主源正常时零开销） ----
    def _fallback_provider(self, kind: str):
        if kind in self._fallbacks:
            return self._fallbacks[kind]
        prov = None
        try:
            from .pytdx_provider import PyTdxProvider
            prov = PyTdxProvider(self._tdx_path)
        except Exception:
            prov = None
        self._fallbacks[kind] = prov
        return prov

    def _fetch_fallback(self, kind: str, codes: list):
        """调用兜底源；失败进入冷却，避免每个行情点都重试一遍。"""
        if time.time() < self._fallback_fail_until.get(kind, 0.0):
            return {}, None
        prov = self._fallback_provider(kind)
        if prov is None:
            self._fallback_fail_until[kind] = time.time() + self.FALLBACK_FAIL_S
            return {}, None
        quotes = prov.get_realtime_quotes(codes, force=True) or {}
        if not quotes:
            self._fallback_fail_until[kind] = time.time() + self.FALLBACK_FAIL_S
            return {}, None
        return quotes, prov.last_realtime_meta()

    def _fetch_eltdx(self, codes: list):
        """主源：eltdx MAC 通道快照。"""
        import os as _os
        if _os.environ.get("PYTEST_CURRENT_TEST"):
            return {}, None
        try:
            from .eltdx_rt import EltdxRealtime
        except Exception:
            return {}, None
        try:
            rt = getattr(self, "_eltdx_rt_obj", None)
            if rt is None:
                rt = EltdxRealtime()
                self._eltdx_rt_obj = rt
            return rt.fetch(codes)
        except Exception:
            return {}, None

    def _fetch_pytdx(self, codes: list):
        """兜底源：pytdx 直连 get_security_quotes（批量 80 只/请求）。"""
        return self._fetch_fallback("pytdx", codes)

    def _fetch_mootdx(self, codes: list):
        """主源（串行壳）：把共享客户端上的整段取数串起来跑。

        客户端是跨线程共享的单条 socket，并发收发会串包；复用又是性能前提，
        所以这里串行化，而不是给每个线程各建一个客户端。
        """
        with self._client_lock:
            return self._fetch_mootdx_serial(codes)

    def _fetch_mootdx_serial(self, codes: list):
        """主源：mootdx 批量取行情，返回 (quotes, meta)。

        - 批次异常不再直接 break：连续失败达 RT_FAIL_STREAK 才判定客户端失效，
          其余批次如实记为失败并打印覆盖度（不再静默少票）。
        - 批间检查截止时间：僵尸机单请求可能卡几十秒，超时后不再继续下一批，
          避免兜底链已放弃、后台线程还在慢慢啃全市场。
        - meta 带最新一行的 servertime，供兜底链做快照新鲜度校验。
        """
        client = self._get_client()
        if client is None:
            return {}, None
        key = self._client_key
        deadline = time.monotonic() + self.RT_FETCH_BUDGET_S
        cache, failed = {}, []
        rows_seen, fresh_s, fail_streak = 0, None, 0
        for i in range(0, len(codes), self.RT_BATCH):
            if time.monotonic() > deadline:
                failed.extend(codes[i:])
                break
            batch = codes[i:i + self.RT_BATCH]
            try:
                df = client.quotes(symbol=batch)
            except Exception:
                fail_streak += 1
                failed.extend(batch)
                if fail_streak >= self.RT_FAIL_STREAK:
                    failed.extend(codes[i + self.RT_BATCH:])
                    self._mark_client_bad()
                    break
                continue
            fail_streak = 0
            if df is None or df.empty:
                continue
            rows_seen += len(df)
            for _, row in df.iterrows():
                cd = str(row.get("code", "")).strip()
                if len(cd) != 6:
                    continue
                try:
                    cache[cd] = {
                        "open": float(row.get("open", 0) or 0),
                        "high": float(row.get("high", 0) or 0),
                        "low": float(row.get("low", 0) or 0),
                        "price": float(row.get("price", 0) or 0),
                        "prev_close": float(row.get("last_close", 0) or 0),
                        "vol": float(row.get("vol", 0) or 0) * self.RT_VOL_TO_SHARES,
                        "amount": float(row.get("amount", 0) or 0),
                    }
                except Exception:
                    continue
                sec = parse_snapshot_time(row.get("servertime"))[1]
                if sec is not None and (fresh_s is None or sec > fresh_s):
                    fresh_s = sec
        if not cache and rows_seen == 0:
            # 连得上却一行都取不到 → 僵尸机：换机（成功缓存由兜底链持有，不受影响）
            self._mark_client_bad("empty")
            return {}, None
        if failed:
            self._rt_log("[实时] mootdx 覆盖 %d/%d，失败 %d 只（例 %s）"
                         % (len(cache), len(codes), len(failed), ",".join(failed[:5])))
        if not self._client_reported and key:
            self._pool_note(key[0], key[1], ok=True)
            self._client_reported = True
        meta = {"servertime": fresh_s,
                "server": ("%s:%s" % key) if key else ""}
        return cache, meta

    def supports_realtime(self) -> bool:
        return True

    def get_minute_kline(self, code: str, period: int = 1, count: int = 240,
                         date_str: str = "") -> Optional[pd.DataFrame]:
        """实时分钟 K 线（串行壳，见 _client_lock）。"""
        with self._client_lock:
            return self._get_minute_kline_serial(code, period, count, date_str)

    def _get_minute_kline_serial(self, code: str, period: int = 1, count: int = 240,
                                 date_str: str = "") -> Optional[pd.DataFrame]:
        """通过 mootdx 拉取实时分钟 K 线，供盘中分时/分钟页使用。"""
        client = self._get_client()
        if client is None:
            return None
        try:
            freq = 8 if int(period) == 1 else 1
            symbol = code
            data = client.bars(symbol=symbol, frequency=freq,
                               start=0, offset=min(int(count), 800))
            if data is None or len(data) == 0:
                return None
            df = pd.DataFrame(data) if not isinstance(data, pd.DataFrame) else data
            out = normalize_minute_bars(df)
            if out is None or not date_str:
                return out
            out = out[out["datetime"].dt.strftime("%Y%m%d") == str(date_str)]
            return out.reset_index(drop=True) if len(out) else None
        except Exception:
            self._mark_client_bad()
            return None
