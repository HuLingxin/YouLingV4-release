# -*- coding: utf-8 -*-
import threading, time, sys, weakref, os
from typing import Optional

import pandas as pd
from .provider import DataProvider, normalize_minute_bars
from .realtime_chain import parse_snapshot_time
from .tdx_provider import TdxProvider
from .name_fetch import cached_stock_name_map, fetch_full_security_list


# 在线全量名单的单飞锁：状态栏 / 扫描 / 贪恐可能同时问股票池，只允许一次联网。
# 用模块级锁而不是实例属性——实例属性会被带进子进程（见 DataProvider.__reduce__）。
_UNIVERSE_LOCK = threading.Lock()

# 每线程一条 socket：一个 provider 实例会被 L1 线程池回退 / 盘中刷新 / 贪恐实时 /
# 名称与名单抓取并发使用，共用同一个 TdxHq_API 时 A 的 disconnect() 会把 B 正在读的
# socket 关掉（真机复现：WinError 10038「在一个非套接字上尝试了一个操作」/ 10054，
# 并发压测 85 次调用里 53 次空返回）。pytdx 默认 TdxHq_API(multithread=False) 的
# self.lock 是 None，命令级也没有串行保护，只能在 provider 层把连接按线程隔离。
# 用模块级 WeakKeyDictionary[provider] -> threading.local：与 _UNIVERSE_LOCK 同风格
# （实例属性会被带进子进程，threading.local 又不可 pickle，见 DataProvider.__reduce__）。
_API_LOCALS = weakref.WeakKeyDictionary()
_API_LOCALS_LOCK = threading.Lock()
# 护 _best_server / _rt_cache / _rt_cache_time：并发取数后不再是单线程写。
_STATE_LOCK = threading.Lock()


class PyTdxProvider(DataProvider):
    """pytdx 网络数据源。通过 pytdx 获取实时行情、历史K线、股票列表。"""

    _SERVERS = [  # 已由 engine.tdx_server_pool 管理，此处仅供引用
        ("180.153.18.170", 7709),
        ("180.153.18.172", 80),
        ("115.238.56.198", 7709),
        ("218.75.126.9", 7709),
        ("60.191.117.167", 7709),
    ]

    # A 股选股范围前缀（沪深主板/科创/创业板）
    _AS_PREFIXES = ("60", "68", "00", "30")
    # 名单水位：实测在线全量 5224 只、本机完整本地目录 5154 只；
    # 低于此值视为「本地只下了一部分 / 在线没拉全」，明显残缺时走在线兜底。
    _UNIVERSE_MIN_CODES = 3000
    _UNIVERSE_TTL_S = 1800  # 在线全量名单缓存时长（秒）

    def _disconnect_quietly(self, api):
        """尽力断连：失败/异常路径也必须断，否则半开 socket 会让 provider 无法 pickle。"""
        if api is None:
            return
        try:
            api.disconnect()
        except Exception:
            pass

    def __init__(self, tdx_path: str = ""):
        self._tdx_path = str(tdx_path or "")
        self._local = TdxProvider(tdx_path) if tdx_path else None
        self._api = None
        self._best_server = None
        self._rt_cache = {}
        self._rt_cache_time = 0
        self._last_rt_meta = {}
        self._online_universe = None        # 在线全量 A 股代码（未按 prefixes 过滤）
        self._online_universe_ts = 0.0
        self._online_universe_day = ""

    def _get_api(self):
        """取**本线程**的 TdxHq_API：每线程一条 socket，互不 disconnect。

        5 个取数点各自 connect() → finally disconnect()，共用一个实例级 api 时并发
        调用会把别人在飞的请求打断。同一线程内仍复用同一个对象（行为与旧实现一致）。
        self._api 保留为显式注入入口：非 None 时优先用它（测试替身与老用法）。
        """
        with _STATE_LOCK:
            injected = self._api
        if injected is not None:
            return injected
        with _API_LOCALS_LOCK:
            local = _API_LOCALS.get(self)
            if local is None:
                local = threading.local()
                _API_LOCALS[self] = local
        api = getattr(local, "api", None)
        if api is not None:
            return api
        try:
            from pytdx.hq import TdxHq_API
        except ImportError:
            raise RuntimeError("pytdx not installed. pip install pytdx")
        api = TdxHq_API()
        local.api = api
        return api

    def _clear_best_server(self):
        """标记当前服务器不可用（并发下读写都要过 _STATE_LOCK，避免半更新可见）。"""
        with _STATE_LOCK:
            self._best_server = None

    def _resolve_server(self):
        with _STATE_LOCK:
            if self._best_server:
                return self._best_server
        from engine.tdx_server_pool import get_pool
        pool = get_pool()
        ip, port = pool.get_server()
        with _STATE_LOCK:
            self._best_server = (ip, port)
            return self._best_server

    # ---- 历史K线 ----
    def get_kline(self, code: str, max_bars: int = 800, adjust: str = "none"):
        if self._local:
            df = self._local.get_kline(code, max_bars, adjust=adjust)
            if df is not None and len(df) > 0:
                return df
        try:
            api = self._get_api()
            ip, port = self._resolve_server()
            if not api.connect(ip, port):
                from engine.tdx_server_pool import get_pool
                get_pool().mark_failed()
                self._clear_best_server()
                self._disconnect_quietly(api)
                return None
            market = 1 if code.startswith("6") else 0
            try:
                records = api.get_security_bars(9, market, code, 0, max_bars)
            finally:
                self._disconnect_quietly(api)
            if not records:
                return None
            try:
                from engine.tdx_server_pool import get_pool
                get_pool().mark_success(ip, port, "pytdx")
            except Exception:
                pass
            # pytdx 的 records 是 dict 列表，键为 open/close/high/low/vol/amount/
            # year/month/day/hour/minute/datetime，价格在 parser 里已经 /1000 折成元。
            # 旧实现按 ["date", ...] 强行定列：没有 date 这个键，日期列整列 NaN；再对
            # 价格 /100，读数还会小 100 倍。这条路径只在没有本地 TDX 目录（异机）时才
            # 走，所以本机测试一直没暴露。改成与 engine.downloader 同口径：日期由
            # year/month/day 拼 YYYYMMDD，价格原样，列名与本地 .day 一致。
            df = pd.DataFrame(records)
            df["date"] = pd.to_datetime(
                {"year": df["year"], "month": df["month"], "day": df["day"]}
            ).dt.strftime("%Y%m%d")
            df = df[["date", "open", "high", "low", "close", "amount", "vol"]]
            return df.sort_values("date").reset_index(drop=True)
        except Exception as e:
            print(f"[PyTdxProvider] kline err {code}: {e}", file=sys.stderr)
            return None

    def get_stock_list(self, prefixes=None):
        """股票池 [(code, "")...]。

        本地目录可用且有完整日线 → 用本地（老机行为不变）；
        本地目录不存在或只下载了一部分（新机常见一两千只）→ 在线分页拉全量。
        旧实现在线分支只请求第 0 页：实测深市回 1000 条其中 A 股 631 条、
        沪市第 0 页恒为空，于是整轮扫描的池子只剩几百到一千五百只（排 ST 后 ~1419 只）。
        """
        if prefixes is None:
            prefixes = list(self._AS_PREFIXES)
        local = []
        if self._local is not None:
            local = self._local.get_stock_list(prefixes) or []
            if len(local) >= self._UNIVERSE_MIN_CODES:
                return local
            print("[PyTdxProvider] 本地股票池仅 %d 只（< %d），改用在线全量名单"
                  % (len(local), self._UNIVERSE_MIN_CODES), file=sys.stderr)
        codes = self._online_universe_codes()
        if codes:
            return [(c, "") for c in codes if any(c.startswith(p) for p in prefixes)]
        return local

    def _online_universe_codes(self) -> list:
        """在线全量 A 股代码（30 分钟 + 跨自然日失效 + 并发单飞）。失败返回 []。"""
        day = time.strftime("%Y%m%d")
        if (self._online_universe and self._online_universe_day == day
                and time.time() - self._online_universe_ts < self._UNIVERSE_TTL_S):
            return self._online_universe
        with _UNIVERSE_LOCK:
            # 双检：拿到锁的可能是刚被别人填好的那次
            if (self._online_universe and self._online_universe_day == day
                    and time.time() - self._online_universe_ts < self._UNIVERSE_TTL_S):
                return self._online_universe
            codes = self._fetch_universe_codes(self._AS_PREFIXES)
            if len(codes) >= self._UNIVERSE_MIN_CODES:
                self._online_universe = codes
                self._online_universe_ts = time.time()
                self._online_universe_day = day
                return codes
            return self._online_universe or codes

    def _fetch_universe_codes(self, prefixes) -> list:
        """在线分页拉全量 A 股代码；失败返回 []（不抛异常、不留半开连接）。"""
        api = None
        try:
            api = self._get_api()
            ip, port = self._resolve_server()
            if not api.connect(ip, port):
                self._clear_best_server()
                try:
                    from engine.tdx_server_pool import get_pool
                    get_pool().mark_failed()
                except Exception:
                    pass
                self._disconnect_quietly(api)
                return []
            nm = fetch_full_security_list(api, prefixes=tuple(prefixes))
            if len(nm) < self._UNIVERSE_MIN_CODES:
                print("[PyTdxProvider] 在线股票池仅 %d 只（< %d），可能没拉全"
                      % (len(nm), self._UNIVERSE_MIN_CODES), file=sys.stderr)
                return [c for c in nm]
            try:
                from engine.tdx_server_pool import get_pool
                get_pool().mark_success(ip, port, "pytdx")
            except Exception:
                pass
            return [c for c in nm]
        except Exception as e:
            print(f"[PyTdxProvider] 在线股票池拉取失败: {e}", file=sys.stderr)
            return []
        finally:
            self._disconnect_quietly(api)

    def get_stock_name_map(self) -> dict:
        """获取股票代码→名称映射（只读本地/内存缓存，绝不触网）。"""
        return cached_stock_name_map(self)

    def supports_name_online(self) -> bool:
        """可通过 pytdx 在线交易所刷新名称表。"""
        return True

    def fetch_online_name_map(self) -> dict:
        """分页拉取沪深全量证券列表修复名称不全（原实现只取第 0 页≤1000 只）。"""
        try:
            api = self._get_api()
            ip, port = self._resolve_server()
            if not api.connect(ip, port):
                from engine.tdx_server_pool import get_pool
                get_pool().mark_failed()
                self._clear_best_server()
                self._disconnect_quietly(api)
                return {}
            try:
                nm = fetch_full_security_list(api)
            finally:
                self._disconnect_quietly(api)
            if len(nm) >= 500:
                try:
                    from engine.tdx_server_pool import get_pool
                    get_pool().mark_success(ip, port, "pytdx")
                except Exception:
                    pass
                return nm
            return {}
        except Exception as e:
            print(f"[PyTdxProvider] name fetch err: {e}", file=sys.stderr)
            return {}

    def get_latest_date(self):
        if self._local:
            return self._local.get_latest_date()
        return ""

    def invalidate_caches(self):
        if self._local:
            self._local.invalidate_caches()
        self._online_universe = None
        self._online_universe_ts = 0.0
        self._online_universe_day = ""

    # ---- 实时行情 ----
    RT_BATCH = 80                 # 单次行情请求上限（pytdx 协议）
    # 单位口径（勿改错）：TDX 原始报价 vol 单位是「手」（与本地 .day 同口径），
    # 而 _stitch_realtime()/merge_today_realtime() 按「实时 vol 单位为股」再除 100。
    # 所以这里必须 ×100 返回，两边相抵后与 .day 序列同口径（与 MootdxProvider 一致，
    # 否则同一次扫描换个数据源就会得出不同的量比/放量结论）。
    RT_VOL_TO_SHARES = 100

    def _eltdx_rt(self):
        rt = getattr(self, "_eltdx_rt_obj", None)
        if rt is None:
            from .eltdx_rt import EltdxRealtime
            rt = EltdxRealtime()
            self._eltdx_rt_obj = rt
        return rt

    def get_realtime_quotes(self, codes: list, force: bool = False) -> dict:
        # 网络失效快速失败：首次失败后进入冷却，冷却期直接返回，避免批量超时
        if self._rt_cooldown_active():
            return {}
        now = time.time()
        if not force:
            with _STATE_LOCK:
                if (self._rt_cache and now - self._rt_cache_time < 60
                        and all(c in self._rt_cache for c in codes)):
                    return self._rt_cache
        if not codes:
            return {}
        try:
            api = self._get_api()
            ip, port = self._resolve_server()
            if not api.connect(ip, port):
                self._mark_rt_failed()
                return {}
            cache = {}
            fresh_s, failed = None, []
            try:
                for i in range(0, len(codes), self.RT_BATCH):
                    batch = codes[i: i + self.RT_BATCH]
                    try:
                        # 批量取：逐只请求在全市场名单上要几千次往返（曾拖垮盘中扫描）
                        quotes = api.get_security_quotes(
                            [(1 if c.startswith("6") else 0, c) for c in batch])
                    except Exception:
                        failed.extend(batch)
                        continue
                    for q in (quotes or []):
                        cd = str(q.get("code", "")).strip()
                        if len(cd) != 6:
                            continue
                        try:
                            cache[cd] = {
                                "open": float(q.get("open", 0) or 0),
                                "high": float(q.get("high", 0) or 0),
                                "low": float(q.get("low", 0) or 0),
                                "price": float(q.get("price", 0) or 0),
                                "prev_close": float(q.get("last_close", 0) or 0),
                                "vol": float(q.get("vol", 0) or 0) * self.RT_VOL_TO_SHARES,
                                "amount": float(q.get("amount", 0) or 0),
                            }
                        except Exception:
                            continue
                        sec = parse_snapshot_time(q.get("servertime"))[1]
                        if sec is not None and (fresh_s is None or sec > fresh_s):
                            fresh_s = sec
            finally:
                try:
                    api.disconnect()
                except Exception:
                    pass
            if not cache:
                # pytdx 标准通道已不可用，回退 eltdx MAC 通道报价
                if not os.environ.get("PYTEST_CURRENT_TEST"):
                    try:
                        rt = self._eltdx_rt()
                        cache = rt.quotes(codes)
                        if cache:
                            with _STATE_LOCK:
                                self._rt_cache = cache
                                self._rt_cache_time = now
                                self._last_rt_meta = {"snapshot_time": "",
                                                      "server": "eltdx"}
                            return cache
                    except Exception:
                        cache = {}
                if not cache:
                    self._mark_rt_failed()
                    return {}
            if failed:
                print("[PyTdxProvider] 实时行情覆盖 %d/%d，失败 %d 只"
                      % (len(cache), len(codes), len(failed)), file=sys.stderr)
            with _STATE_LOCK:
                self._rt_cache = cache
                self._rt_cache_time = now
                self._last_rt_meta = {"servertime": fresh_s,
                                      "server": "%s:%s" % (ip, port)}
            return cache
        except Exception as e:
            print(f"[PyTdxProvider] rt err: {e}", file=sys.stderr)
            self._mark_rt_failed()
            return {}

    def supports_realtime(self) -> bool:
        return True

    def get_minute_kline(self, code: str, period: int = 1, count: int = 240,
                         date_str: str = "") -> Optional[pd.DataFrame]:
        """通过 pytdx 拉取实时分钟 K 线，供盘中分时/分钟页使用。"""
        try:
            api = self._get_api()
            ip, port = self._resolve_server()
            if not api.connect(ip, port):
                from engine.tdx_server_pool import get_pool
                get_pool().mark_failed()
                self._clear_best_server()
                self._disconnect_quietly(api)
                return None
            freq = 8 if int(period) == 1 else 1
            market = 1 if code.startswith("6") else 0
            try:
                records = api.get_security_bars(
                    freq, market, code, 0, min(int(count), 800))
            finally:
                self._disconnect_quietly(api)
            if not records:
                return None
            df = api.to_df(records).rename(columns={"vol": "volume"})
            out = normalize_minute_bars(df)
            if out is None or not date_str:
                return out
            out = out[out["datetime"].dt.strftime("%Y%m%d") == str(date_str)]
            return out.reset_index(drop=True) if len(out) else None
        except Exception:
            return None
